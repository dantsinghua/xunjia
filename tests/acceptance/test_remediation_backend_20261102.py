"""Independent XCR regression from original isolated red counterexamples."""
from tests.negotiation_support import bound_watermark_adapters
from tests.negotiation_support import bound_watermark_adapters
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from server.negotiation.application_store import ApplicationStore
from server.negotiation.service import Inquiry, digest
from server.negotiation.runtime import Dispatcher, Inbox
from server.negotiation.engine import Engine
from server.negotiation.http import router
from server.negotiation.prices import LimitPolicy
from server.negotiation.settings import Aggregation
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.negotiation_support import command_basis


class Clock:
    def __init__(self): self.value=1793577600.0
    def __call__(self): return self.value
    def tick(self, n=1): self.value+=n

def setup(path):
    path.mkdir(exist_ok=True)
    clock=Clock()
    store=ApplicationStore('sqlite:///'+str(path/'review.db'),clock=clock,initialize=True)
    store.bind_account('owner','account','workbench')
    service=Inquiry(store)
    return store,service,clock

def submit(service, request='request', peers=None):
    return service.send_direct('owner',request,[dict(code='SYN-A',name='Synthetic bond',our_side='BUY',volume_wan='1000',opening_yield_pct='3.2',limit_yield_pct='3.1',step_bp='1',peer_ids=peers or ['peer'])])['commands']

def receipt(service,cid,status,evidence='synthetic',native_id=None,**extra):
    row=service.commands_core.get('owner',cid)
    with service.store.db.transaction(write=False) as tx:
        t=service.store._thread(tx,'owner',row['thread_id'])
    return service.commands_core.receipt('owner',cid,account_uid=t['account_uid'],peer_uid=t['peer_uid'],content_hash=row['content_hash'],status=status,evidence=evidence,native_id=native_id,**extra)

@pytest.mark.parametrize('count', [20, 21, 50])
def test_dispatcher_starvation(tmp_path, count):
    store,service,clock=setup(tmp_path/'dispatch')
    cmds=submit(service,peers=['peer-'+str(i) for i in range(count)])
    # Distinct creation times model ordinary sequential requests and remove SQL tie order.
    with store.write('owner') as tx:
        for i,c in enumerate(cmds):
            tx.execute('UPDATE xj2_command SET created_at=? WHERE command_id=?',(clock()+i/100,c['command_id']))
    class Transport:
        adapters=bound_watermark_adapters('owner', 'account', 'workbench')
        def __init__(self): self.checked=[]; self.sent=[]
        def send(self,wire):
            self.sent.append(wire['command_id'])
            return {**wire,'status':'accepted'}
        def reconcile(self,wire):
            self.checked.append(wire['command_id'])
            return {**wire,'status':'unknown','evidence':'native-status-still-uncertain'}
        cancel=reconcile
    transport=Transport(); dispatcher=Dispatcher(service,transport)
    dispatcher.run_once(); clock.tick(6); dispatcher.run_once()
    for _ in range(5): clock.tick(6); dispatcher.run_once()
    unqueried=set(c['command_id'] for c in cmds)-set(transport.checked)
    assert not unqueried, 'Due reconciliation starved'
    assert len(transport.sent)==len(set(transport.sent))==count

def test_conflict_resolution(tmp_path):
    store,service,clock=setup(tmp_path/'conflict')
    cid=submit(service)[0]['command_id'];service.commands_core.claim('owner',cid)
    receipt(service,cid,'FAILED','native-failed')
    receipt(service,cid,'SENT','late-native-sent','native-1')
    app=FastAPI()
    @app.middleware('http')
    async def owner(request,call_next):
        request.state.user=SimpleNamespace(user_id='owner')
        return await call_next(request)
    app.include_router(router(service,None,None,None))
    row=service.commands_core.get('owner',cid)
    with TestClient(app) as client:
        response=client.post('/api/im/receipts/'+cid+'/reconcile',json=dict(confirmed=True,expected_result_hash=service.commands_core.review('owner',cid)['expected_result_hash'],status='SENT',native_id='native-1',evidence='operator-verified-native-1'))
    assert response.status_code==200 and response.json()['data']['state']=='SENT'
    result=json.loads(service.commands_core.get('owner',cid)['result_json'])
    assert set(result['terminal_statuses'])=={'FAILED','SENT'}
    receipt(service,cid,'FAILED','native-failed')
    receipt(service,cid,'SENT','late-native-sent','native-1')
    assert service.commands_core.get('owner',cid)['state']=='SENT'
    for index in range(65):
        receipt(service,cid,'UNKNOWN',f'later-observation-{index}')
    receipt(service,cid,'FAILED','native-failed')
    assert service.commands_core.get('owner',cid)['state']=='SENT'
    with store.db.transaction(write=False) as tx:
        assert store._member(tx,'owner',row['member_id'])['send_allowed']==0
    receipt(service,cid,'FAILED','new-independent-failure')
    assert service.commands_core.get('owner',cid)['state']=='UNKNOWN'

def test_duplicate_outbound(tmp_path):
    store,service,clock=setup(tmp_path/'duplicate')
    cid=submit(service)[0]['command_id'];row=service.commands_core.get('owner',cid);mid=row['member_id']
    receipt(service,cid,'CANCELLED','not-submitted')
    binding=SimpleNamespace(owner_user_id='owner',account_uid='account',workbench_id='workbench',channel='qidian')
    envelope=dict(owner_user_id='owner',account_uid='account',workbench_id='workbench',peer_id='peer',kind='event',created_at=clock(),manual_fence_id='fence-1',manual_fence_version=1,
        payload=dict(peer_id='peer',event_id='human-event-1',source_seq=1,text='manual message',trade_day=service.trade_day(),occurred_at=clock(),direction='out',native_id='manual-native-1'))
    inbox=Inbox(service,None)
    first=inbox.apply(binding,envelope)
    store.set_sending('owner',True,member_id=mid)
    with store.db.transaction(write=False) as tx: before=store._member(tx,'owner',mid)['send_allowed']
    second=inbox.apply(binding,envelope)
    with store.db.transaction(write=False) as tx: after=store._member(tx,'owner',mid)['send_allowed']
    assert first==second and before==1 and after==1

@pytest.mark.parametrize('blocked_state', ['RETRY','RUNNING'])
def test_analysis_starvation(tmp_path, blocked_state):
    store,service,clock=setup(tmp_path/'analysis')
    tids=[]
    for i in range(11):
        gid=store.create_group('owner',bond_code='SYN-'+str(i),our_side='BUY',target_volume='1000',trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','3.1'))
        mid,tid=store.add_member('owner',gid,account_uid='account',peer_uid='peer-'+str(i));tids.append(tid)
        store.ingest('owner',tid,event_id='event-'+str(i),source_seq=1,text='synthetic',trade_day=service.trade_day())
        clock.tick()
    for tid in tids[:10]:
        job=store.claim_analysis('owner',tid,force=True)
        if blocked_state=='RETRY':
            store.fail_analysis('owner',job['analysis_id'],job['lease_token'],reason='fixture-existing-backoff',retry_after_seconds=60)
    class Client:
        def analyze(self,snapshot): return dict(schema_version='2.2',scopes={},observations=[])
        def decide(self,context): raise AssertionError('unexpected model call')
    engine=Engine(service,Client(),None,aggregation=Aggregation(0,0,1000,'review-fixture'))
    result=engine.run_once()
    with store.db.transaction(write=False) as tx:
        eleventh=tx.execute('SELECT COUNT(*) n FROM xj2_analysis WHERE thread_id=?',(tids[10],)).fetchone()['n']
    assert result['analyzed']==1 and eleventh==1

@pytest.mark.parametrize('explicit', [False,True])
@pytest.mark.parametrize('timing', ['before','missing','future','after'])
@pytest.mark.parametrize('question_timestamp', [False,True])
def test_delayed_reconfirmation(tmp_path, explicit, timing, question_timestamp):
    from datetime import date,timedelta
    store,service,clock=setup(tmp_path/'reconfirmation')
    today=service.trade_day();yesterday=(date.fromisoformat(today)-timedelta(days=1)).isoformat()
    gid=store.create_group('owner',bond_code='SYN-A',our_side='BUY',target_volume='1000',trade_day=yesterday,policy=LimitPolicy('ABSOLUTE','3.1'),send_allowed=True)
    mid,tid=store.add_member('owner',gid,account_uid='account',peer_uid='peer')
    store.set_sending('owner',True)
    store.rollover('owner',gid,trade_day=today)
    cmd=service.commands_core.propose('owner',mid,basis=command_basis(service.commands_core, 'owner',mid),request_id='reconfirm',proposal=dict(kind='RECONFIRM',text='Please confirm today'),validator=lambda body:body,expires_at=clock()+120)
    cid=cmd['command_id'];assert service.commands_core.claim('owner',cid)
    sent_at=clock();receipt(service,cid,'SENT','real-synthetic-native-receipt','reconfirm-native',
        **({'occurred_at':clock()} if question_timestamp else {}))
    class Client:
        def analyze(self,snapshot):
            raw=snapshot['messages'][-1]
            changes=dict(price=dict(kind='YIELD',value='3.20'),volume_wan='1000',assertion='QUOTE',validity='ACTIVE',finality='NEGOTIABLE')
            if explicit: changes['confirmed_day']=today
            return dict(schema_version='2.2',scopes={raw['message_id']:[mid]},observations=[dict(member_id=mid,side='ofr',changes=changes,evidence={k:[raw['message_id']] for k in changes})])
    engine=Engine(service,Client(),None,aggregation=Aggregation(0,0,1000,'review-fixture'))
    assert engine.analyze_thread('owner',tid,force=True)['facts_committed']
    clock.tick(5)
    occurred={'before':sent_at-60,'missing':None,'future':clock()+60,'after':clock()}[timing]
    message=store.ingest('owner',tid,event_id='delayed-before-question',source_seq=1,text='SYN-A 3.20出1000万',trade_day=today,occurred_at=occurred)
    result=engine.analyze_thread('owner',tid,force=True)
    with store.db.transaction(write=False) as tx: remaining=store._member(tx,'owner',mid)['reconfirm_day']
    quote=store.quote('owner',mid,'ofr')
    if timing=='after' and question_timestamp:
        assert not result['rejected'] and remaining is None and quote.confirmed_day==today
    else:
        assert remaining==today and quote.confirmed_day is None
        assert bool(result['rejected']) is explicit

def test_qa_receipt_restore_loss(tmp_path):
    import time
    from server.qa_workflow import QAWorkflow
    from server.qa_history import QAHistory
    prefix=tmp_path/'qa-migration'
    workflow=QAWorkflow(None,config_path=prefix/'config'/'qa-workflow.json')
    history=QAHistory(prefix/'state'/'qa-history.db')
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',('historical-source','old-owner',time.time()-1000,'historical-receipt',json.dumps(dict(action='smalltalk',as_of='2026-11-01T10:00:00+08:00'))))
        db.execute('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',('control-source','control-owner',time.time()-1000,'control-receipt',json.dumps(dict(action='smalltalk',as_of='2026-11-01T10:00:00+08:00'))))
    history.restore_receipts('control-owner',workflow)
    control=len(history.list('control-owner')['items'])
    assert control==1
    workflow._capability('other-owner',dict(revision='fixture-saved-revision',capability_secret='synthetic-review-secret'))
    history.restore_receipts('old-owner',workflow)
    result=history.list('old-owner')
    # DPR11 moves full expired rows into the same SQLite archive before
    # revoking capability authority; persistence is independent of hot-table location.
    with workflow._db() as db:
        retained=db.execute('SELECT COUNT(*) FROM (SELECT nonce FROM qa_run UNION ALL SELECT nonce FROM qa_run_archive) WHERE nonce=?',('historical-source',)).fetchone()[0]
    assert retained==1 and len(result['items'])==1



def test_retired_unknown_remains_visible_and_blocks_after_new_context_ack(tmp_path):
    from server.fresh_state import clear_workspace
    store,service,clock=setup(tmp_path/'retired')
    cid=submit(service)[0]['command_id'];assert service.commands_core.claim('owner',cid)
    dispatcher=Dispatcher(service,None);wire=dispatcher._wire('owner',service.commands_core.get('owner',cid))
    receipt(service,cid,'UNKNOWN','old-native-unresolved')
    original=service.commands_core.get('owner',cid)
    with store.write('owner') as tx:
        clear_workspace(tx,'owner',clock=clock)
        tx.execute('UPDATE xj2_binding SET version=version+1,config_json=? WHERE owner_id=?',
                   (json.dumps({'context_id':'new-context','context_ready':True,'context_epoch':0}),'owner'))
    group=store.create_group('owner',bond_code='NEW.IB',our_side='BUY',target_volume='1000',
                            trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','3.1'))
    store.add_member('owner',group,account_uid='account',peer_uid='peer')
    new=service.manual_send('owner','peer','new synthetic text','new-request')['command_id']
    assert service.commands_core.claim('owner',new) is None
    assert service.commands_core.claim('owner',cid) is None
    visible=service.commands_core.unresolved('owner')
    old=next(row for row in visible if row['command_id']==cid)
    assert old['review_context']['retired'] is True
    assert old['review_context']['account_uid']=='account'
    assert service.commands_core.unresolved('other-owner')==[]
    assert dispatcher._wire('owner',old)==wire
    retained=service.commands_core.get('owner',cid)
    for key in ('body_json','content_hash','basis_json','result_json','state'):
        assert retained[key]==original[key]
    service.commands_core.adjudicate('owner',cid,confirmed=True,
        expected_result_hash=old['expected_result_hash'],status='FAILED',evidence='operator verified no execution')
    # Resolving historical delivery does not authorize a new send.
    assert service.commands_core.claim('owner',new) is None
    with store.db.transaction(write=False) as tx:
        pending=service.commands_core.get('owner',new)
        assert store._member(tx,'owner',pending['member_id'])['send_allowed']==0


@pytest.mark.parametrize('mutation',['receipt','context','fence','owner'])
def test_human_adjudication_rejects_stale_evidence_or_changed_scope(tmp_path,mutation):
    from server.negotiation.prices import InvalidFact
    store,service,clock=setup(tmp_path/'fencing')
    cid=submit(service)[0]['command_id'];assert service.commands_core.claim('owner',cid)
    receipt(service,cid,'UNKNOWN','initial-unknown')
    reviewed=service.commands_core.review('owner',cid)
    owner='owner'
    if mutation=='receipt':receipt(service,cid,'UNKNOWN','additional-native-evidence')
    elif mutation=='owner':owner='other-owner'
    else:
        with store.write('owner') as tx:
            if mutation=='context':
                tx.execute('UPDATE xj2_binding SET version=version+1 WHERE owner_id=?',('owner',))
            else:
                tx.execute('UPDATE xj2_thread SET receiver_fence_version=receiver_fence_version+1 WHERE thread_id=?',(reviewed['thread_id'],))
    with pytest.raises(InvalidFact):
        service.commands_core.adjudicate(owner,cid,confirmed=True,
            expected_result_hash=reviewed['expected_result_hash'],status='FAILED',evidence='operator judgment')
    assert service.commands_core.get('owner',cid)['state']=='UNKNOWN'


def test_duplicate_manual_event_has_no_new_control_fence_and_invalid_event_rolls_back(tmp_path):
    from server.negotiation.prices import InvalidFact
    store,service,clock=setup(tmp_path/'atomic')
    cid=submit(service)[0]['command_id'];row=service.commands_core.get('owner',cid)
    receipt(service,cid,'CANCELLED','not-submitted')
    binding=SimpleNamespace(owner_user_id='owner',account_uid='account',workbench_id='workbench',channel='qidian')
    envelope=dict(owner_user_id='owner',account_uid='account',workbench_id='workbench',peer_id='peer',kind='event',created_at=clock(),
        payload=dict(peer_id='peer',event_id='event-atomic',source_seq=1,text='manual',trade_day=service.trade_day(),occurred_at=clock(),direction='out',native_id='manual-native'))
    inbox=Inbox(service,None);inbox.apply(binding,envelope);store.set_sending('owner',True,member_id=row['member_id'])
    def controls():
        with store.db.transaction(write=False) as tx:
            return dict(store._member(tx,'owner',row['member_id'])),dict(store._thread(tx,'owner',row['thread_id']))
    before=controls();inbox.apply(binding,envelope)
    assert controls()==before
    different={**envelope,'payload':{**envelope['payload'],'text':'same identity changed contents'}}
    with pytest.raises(InvalidFact):inbox.apply(binding,different)
    assert controls()==before
    assert len(store.messages('owner',row['thread_id']))==1


def test_expired_qa_receipts_survive_multiple_batches_restart_and_import_failure(tmp_path,monkeypatch):
    import time
    from server.qa_workflow import QAWorkflow,WorkflowError,CAPABILITY_TTL
    from server.qa_history import QAHistory
    now=[time.time()]
    workflow=QAWorkflow(None,config_path=tmp_path/'config/qa-workflow.json',clock=lambda:now[0])
    history=QAHistory(tmp_path/'state/qa-history.db')
    config={'revision':'fixture-saved-revision','enabled':True,'capability_secret':'synthetic-secret'}
    monkeypatch.setattr(workflow,'_load',lambda:config)
    _,token=workflow._capability('owner',config)
    assert workflow._verify(token)['owner']=='owner'
    now[0]+=CAPABILITY_TTL+1
    with pytest.raises(WorkflowError,match='QA_CAPABILITY_INVALID'):workflow._verify(token)
    with workflow._db() as db:
        db.executemany('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',[
            (f'source-{i}','historical-owner',time.time()-1000-i,f'receipt-{i}',json.dumps({'action':'smalltalk','as_of':'2026-11-01T10:00:00+08:00'})) for i in range(55)])
        original={tuple(row) for row in db.execute("SELECT * FROM qa_run WHERE owner='historical-owner'")}
    workflow._capability('unrelated-owner',config)
    render=workflow.render
    monkeypatch.setattr(workflow,'render',lambda facts:(_ for _ in ()).throw(ValueError('synthetic render failure')))
    history.restore_receipts('historical-owner',workflow)
    assert history.list('historical-owner')['items']==[]
    with workflow._db() as db:
        retained={tuple(row) for row in db.execute("SELECT * FROM qa_run WHERE owner='historical-owner' UNION ALL SELECT * FROM qa_run_archive WHERE owner='historical-owner'")}
        assert retained==original
    monkeypatch.setattr(workflow,'render',render)
    history.restore_receipts('historical-owner',workflow)
    with history.db(write=False) as db:assert 0<db.execute('SELECT COUNT(*) FROM qa_session').fetchone()[0]<=50
    reopened=QAHistory(history.path)
    # Cursor rotation must eventually revisit transient rendering failures,
    # while each call stays bounded and later valid rows are not starved.
    for _ in range(4):reopened.restore_receipts('historical-owner',workflow)
    with reopened.db(write=False) as db:
        assert db.execute('SELECT COUNT(*) FROM qa_session').fetchone()[0]==55
        assert db.execute('SELECT COUNT(*) FROM qa_history_import').fetchone()[0]==55
    assert reopened.list('other-owner')['items']==[]


def test_new_context_ack_does_not_unlock_while_old_native_callback_can_still_complete(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from relay.protocol import Binding
    from server.receiver_ledger import ReceiverLedger
    from server.fresh_state import clear_workspace
    store,service,clock=setup(tmp_path/'native-inflight')
    with store.write('owner') as tx:
        tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',
            (json.dumps({'context_id':'old-context','context_ready':True,'context_epoch':0}),'owner'))
    cid=submit(service)[0]['command_id'];assert service.commands_core.claim('owner',cid)
    wire=Dispatcher(service,None)._wire('owner',service.commands_core.get('owner',cid))
    ledger=ReceiverLedger(tmp_path/'receiver.db',Binding('owner','account','workbench',b'k'*32,b's'*32),clock=clock)
    ledger.activate_context('old-context',1)
    entered,release=Event(),Event()
    def native(command):
        assert ledger.permission(command)
        entered.set()
        if not release.wait(10):raise AssertionError('Test did not release its native callback')
        return {'status':'sent','evidence':'isolated-late-native','native_id':'late-native-id'}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(ledger.execute,wire,native)
        try:
            assert entered.wait(5)
            ack=ledger.activate_context('new-context',2)
            assert ack['context_id']=='new-context' and not future.done()
            assert not ledger.permission(wire)
            with store.write('owner') as tx:
                clear_workspace(tx,'owner',clock=clock)
                tx.execute('UPDATE xj2_binding SET version=version+1,config_json=? WHERE owner_id=?',
                    (json.dumps({'context_id':'new-context','context_ready':True,'context_epoch':0}),'owner'))
            group=store.create_group('owner',bond_code='NEW.IB',our_side='BUY',target_volume='1000',
                trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','3.1'))
            store.add_member('owner',group,account_uid='account',peer_uid='peer')
            new=service.manual_send('owner','peer','new synthetic message','request-new')['command_id']
            assert service.commands_core.claim('owner',new) is None
        finally:release.set()
        outcome=future.result(timeout=5)
    assert outcome['status']=='sent'
    receipt(service,cid,'SENT','isolated-late-native','late-native-id',occurred_at=clock())
    assert service.commands_core.get('owner',cid)['state']=='SENT'
    assert service.commands_core.claim('owner',new) is None
