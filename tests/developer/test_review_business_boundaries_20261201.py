"""Synthetic regressions for quote eligibility, recoverable work and bounded read projections."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
import time

import pytest

from server.negotiation.application_store import ApplicationStore
from server.negotiation.engine import Engine
from server.negotiation.facts import Quote
from server.negotiation.prices import InvalidFact, LimitPolicy, Price
from server.negotiation.runtime import Inbox
from server.negotiation.schema import migrate_review_schema
from server.negotiation.service import Inquiry
from server.negotiation.settings import Settings

DAY='2026-12-01'


def application(tmp_path, *, file=False, clock=time.time):
    url='sqlite:///'+(str(tmp_path/'ledger.db') if file else ':memory:')
    store=ApplicationStore(url,initialize=True,clock=clock,settings=Settings(reply_max_attempts=2))
    store.bind_account('owner','A','WB')
    return store


@pytest.mark.parametrize('side,value',[('BUY','2.099960000'),('SELL','2.100039996')])
def test_cash_result_never_rounds_into_eligible_volume(tmp_path,side,value):
    store=application(tmp_path)
    gid=store.create_group('owner',bond_code='BOND',target_volume='1000',our_side=side,trade_day=DAY,policy=LimitPolicy('ABSOLUTE','2.10'))
    mid,_=store.add_member('owner',gid,account_uid='A',peer_uid='peer')
    kind='ofr' if side=='BUY' else 'bid'
    received=Price('DIRTY_PRICE','98',DAY,computed_yield=value,exact_yield=value,calculation_ref='calc-example')
    assert received.computed_yield=='2.10'
    assert Price.load(received.dump()).as_yield()==Decimal(value)
    historical={'member_id':mid,'status':'VERIFIED','calculation_ref':'old',
                'response':{'data':{'result':{'solver_status':'converged','yield_pct':value}}}}
    with store.write('owner') as tx:
        # An old disk snapshot has the rounded field only. The original receipt remains authoritative.
        stored=Price('DIRTY_PRICE','98',DAY,computed_yield='2.10',calculation_ref='old')
        store._save_quote(tx,mid,Quote(kind,stored,'1000',finality='FINAL',confirmed_day=DAY,revision=1),'analysis')
        store.audit(tx,'owner','cash_conversion_evidence','analysis',{'calculations':[historical]})
    group=store.group_rows('owner')[0]
    assert group['summary']['price_eligible_volume_wan']=='0'
    assert group['summary']['goal_ready'] is False
    assert Decimal(group['peers'][0]['quotes'][kind]['price']['exact_yield'])==Decimal(value)


def inbound_fixture(store, seq):
    binding=SimpleNamespace(owner_user_id='owner',account_uid='A',workbench_id='WB')
    payload={'event_id':str(seq),'peer_id':'peer','source_seq':seq,'text':'harmless local note','trade_day':DAY}
    envelope={'owner_user_id':'owner','account_uid':'A','workbench_id':'WB','peer_id':'peer','kind':'event','payload':payload}
    qid=store.quarantine_inbound('owner',binding,envelope,'private-token',reason='synthetic')
    inbox=Inbox(Inquiry(store),SimpleNamespace(adapters={'A':SimpleNamespace(binding=binding)}))
    return binding,qid,inbox


def test_replay_by_id_with_more_than_a_page_and_owner_only_preview(tmp_path):
    store=application(tmp_path)
    for n in range(1,103):
        _,qid,inbox=inbound_fixture(store,n)
        if n<=100:assert store.resolve_quarantine('owner',qid,'DISCARDED')
    rows=store.quarantined('owner',limit=100)
    assert qid not in {row['quarantine_id'] for row in rows}
    following=store.quarantined('owner',limit=100,after=rows[-1]['quarantine_id'])
    assert {r['quarantine_id'] for r in following}=={r['quarantine_id'] for r in store.quarantined('owner',state='QUARANTINED')}
    item=following[-1]
    assert store.public_quarantine('owner',store.binding_for('owner'),item)['text_preview']=='harmless local note'
    assert 'text_preview' not in store.public_quarantine('other',store.binding_for('owner'),item)
    assert 'text_preview' not in store.public_quarantine('owner',{'account_uid':'other','workbench_id':'WB'},item)
    assert 'envelope' not in store.public_quarantine('owner',store.binding_for('owner'),item)
    assert inbox.replay('owner',qid)['state']=='REPLAYED'
    with pytest.raises(InvalidFact,match='QUARANTINE_NOT_REPLAYABLE'):inbox.replay('other',qid)


def test_discard_cannot_win_after_replay_applies(tmp_path,monkeypatch):
    store=application(tmp_path,file=True)
    _,qid,inbox=inbound_fixture(store,1)
    started,release=Event(),Event()
    apply=inbox.apply
    def held(*args):
        out=apply(*args)
        started.set()
        assert release.wait(5)
        return out
    monkeypatch.setattr(inbox,'apply',held)
    with ThreadPoolExecutor(2) as pool:
        replay=pool.submit(inbox.replay,'owner',qid)
        try:
            assert started.wait(5)
            discard=pool.submit(store.resolve_quarantine,'owner',qid,'DISCARDED')
        finally:release.set()
        assert replay.result()['state']=='REPLAYED' and discard.result() is False
    assert len(store.quarantined('owner',state='REPLAYED'))==1


def test_failed_replay_rolls_back_business_write_and_keeps_record(tmp_path,monkeypatch):
    store=application(tmp_path,file=True)
    _,qid,inbox=inbound_fixture(store,1)
    apply=inbox.apply
    def fault(*args):
        apply(*args)
        raise RuntimeError('simulated failure before replay commit')
    monkeypatch.setattr(inbox,'apply',fault)
    with pytest.raises(RuntimeError):inbox.replay('owner',qid)
    assert store.quarantined('owner',state='QUARANTINED')[0]['quarantine_id']==qid
    with store.db.transaction(write=False) as tx:
        assert tx.execute('SELECT COUNT(*) FROM xj2_message').fetchone()[0]==0


def test_expired_reply_claims_stop_at_budget(tmp_path,monkeypatch):
    now=[10000.]
    store=application(tmp_path,clock=lambda:now[0])
    group=store.create_group('owner',bond_code='BOND',target_volume='1',our_side='BUY',trade_day=DAY,policy=LimitPolicy('ABSOLUTE','2.10'))
    mid,_=store.add_member('owner',group,account_uid='A',peer_uid='peer')
    engine=Engine(Inquiry(store),object(),None)
    def due(tx,*args):
        old=tx.execute('SELECT * FROM xj2_reply_job WHERE member_id=?',(mid,)).fetchone()
        return None if old and old['state'] in engine.REPLY_TERMINAL else ({},'REPLY','request',dict(old) if old else None)
    monkeypatch.setattr(engine,'_reply_due',due)
    monkeypatch.setattr(engine,'_reply_context',lambda *a:{})
    calls=[]
    def timeout(*args,**kw):
        calls.append(1)
        now[0]+=engine.lease_seconds+1
        raise TimeoutError('model exceeded lease')
    monkeypatch.setattr(engine,'_tool_call',timeout)
    for _ in range(4):
        engine.decide_member('owner',mid)
    with store.db.transaction(write=False) as tx:
        row=tx.execute('SELECT state,attempts FROM xj2_reply_job').fetchone()
        assert tuple(row)==('FAILED_REVIEW',2)
        assert tx.execute('SELECT count(*) FROM xj2_command').fetchone()[0]==0
    assert len(calls)==2


def test_007_requires_evidence_column_and_unique_key(tmp_path):
    store=application(tmp_path)
    with store.db.transaction() as tx:
        assert migrate_review_schema(tx)['ready']
        tx.execute('ALTER TABLE xj2_inbound_quarantine RENAME COLUMN envelope_json TO incomplete')
        with pytest.raises(ValueError,match='REVIEW_QUARANTINE_TABLE_INCOMPATIBLE'):
            migrate_review_schema(tx)


def test_snapshot_pending_and_query_count_are_bounded(tmp_path):
    store=application(tmp_path)
    with store.write('owner') as tx:
        for n in range(100):
            tx.execute('INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision) VALUES(?,?,?,?,?,1,0)',
                       (str(n),'owner','WB','A','peer'+str(n)))
            tx.execute("INSERT INTO xj2_message(message_id,thread_id,event_id,content_hash,source_seq,ingest_revision,direction,kind,text,occurred_at,received_at,trade_day,historical) VALUES(?,?,?,?,1,1,'in','message','sample',1,1,?,0)",
                       (str(n),str(n),str(n),'hash',DAY))
    queries=[]
    store.db._memory.set_trace_callback(queries.append)
    snapshot=store.snapshot('owner')
    assert len(snapshot['threads'])==100 and all(t['analysis_pending'] for t in snapshot['threads'])
    assert sum(q.lstrip().upper().startswith('SELECT') for q in queries)<20


def test_background_slow_owner_does_not_block_next_tick(tmp_path,monkeypatch):
    store=application(tmp_path,file=True)
    with store.write('second'):pass
    engine=Engine(Inquiry(store),object(),None,workers=2)
    slow,fast,release=Event(),Event(),Event()
    count=[]
    def step(*,owner):
        if owner=='owner':
            slow.set()
            assert release.wait(5)
        else:
            count.append(1);fast.set()
    monkeypatch.setattr(engine,'run_once',step)
    try:
        engine.tick_background()
        assert slow.wait(3) and fast.wait(3)
        deadline=time.monotonic()+3
        while len(count)<2 and time.monotonic()<deadline:
            engine.tick_background()
            time.sleep(.01)
        assert len(count)>=2
    finally:
        release.set();engine.close()


@pytest.mark.parametrize('broken', ['primary','unique'])
def test_007_refuses_incompatible_identity_constraints(tmp_path,broken):
    from server.negotiation.schema import tables
    store=application(tmp_path)
    ddl=tables()['xj2_inbound_quarantine']
    if broken=='primary':
        ddl=ddl.replace('quarantine_id VARCHAR(64) PRIMARY KEY','quarantine_id VARCHAR(64) NOT NULL')
    else:
        ddl=ddl.replace('UNIQUE(owner_id,envelope_hash)','UNIQUE(envelope_hash,account_uid)')
    with store.db.transaction() as tx:
        tx.execute('DROP TABLE xj2_inbound_quarantine')
        tx.execute(ddl)
        with pytest.raises(ValueError,match='REVIEW_QUARANTINE_TABLE_INCOMPATIBLE'):
            migrate_review_schema(tx,apply=True)
