"""Owner-scoped trace costs, verified against separately timestamped durable facts."""
import json

import pytest

from server.negotiation.commands import Commands
from server.negotiation.prices import InvalidFact, LimitPolicy
from server.negotiation.store import Store
from server.negotiation.trace import message_trace

OWNER = 'trace-owner'
T = 1795651200.0


@pytest.fixture
def timeline(tmp_path):
    now = [T]
    store = Store('sqlite:///' + str(tmp_path / 'trace.db'), clock=lambda: now[0],
                  allow_unbound_threads=True, initialize=True)
    group = store.create_group(OWNER, bond_code='000001.IB', our_side='BUY', target_volume='1',
                               trade_day='2026-11-26', policy=LimitPolicy('ABSOLUTE', '2.2'), send_allowed=True)
    member, thread = store.add_member(OWNER, group, account_uid='account', peer_uid='peer')
    yield store, now, member, thread
    store.db.close()


def add_message(tx, thread, event='incoming', *, occurred=T, received=T+.375, direction='in', historical=0):
    tx.execute("""INSERT INTO xj2_message(message_id,thread_id,event_id,content_hash,source_seq,ingest_revision,
                  direction,kind,text,occurred_at,received_at,trade_day,historical)
                  VALUES('trace-message',?,?,?,1,1,?,'message','合成询价',?,?,'2026-11-26',?)""",
               (thread, event, 'a'*64, direction, occurred, received, historical))


def steps(store, title):
    return [s for s in message_trace(store, OWNER, 'trace-message')['steps'] if s['title'] == title]


def test_observed_analysis_and_message_latency_are_distinct(timeline):
    store, now, _, thread = timeline
    repair = {'initial_elapsed_ms': 21.375, 'repair_elapsed_ms': 0, 'attempted': False}
    with store.write(OWNER) as tx:
        add_message(tx, thread)
        tx.execute('INSERT INTO xj2_analysis VALUES(?,?,0,1,?,?,?,?,?,?,?,?)',
                   ('analysis', thread, 'COMMITTED', 'lease', T+20, 1,
                    json.dumps({'messages':[{'message_id':'trace-message'}]}),
                    json.dumps({'repair':repair}), T+1, T+2.125))
        now[0] = T+2.25
        store.audit(tx, OWNER, 'analysis_duration', 'analysis', {'elapsed_ms': 45.625})
    analysis, = steps(store, '分析记录')
    assert steps(store, '消息已落库')[0]['cost_ms'] == 375
    assert (analysis['cost_label'], analysis['cost_ms']) == ('建任务至提交', 1125)
    assert any('21.375' in chip['v'] and '首' in chip['k'] for chip in analysis['chips'])
    assert not any('修复' in chip['k'] for chip in analysis['chips'])
    assert any(s['cost_ms'] == 45.625 for s in steps(store, '审计记录'))
    with pytest.raises(LookupError):
        message_trace(store, 'different-owner', 'trace-message')


@pytest.mark.parametrize(('native', 'received', 'historical', 'expected'), [
    (0, T, 0, None), (T+1, T, 0, None), (T, T, 0, 0), (T, T+12, 1, 12000)])
def test_native_and_persisted_timestamp_evidence(timeline, native, received, historical, expected):
    store, _, _, thread = timeline
    with store.write(OWNER) as tx:
        add_message(tx, thread, occurred=native, received=received, historical=historical)
    stage, = steps(store, '消息已落库')
    assert stage['cost_ms'] == expected
    if expected is None:
        assert stage['cost'] == '未记录'


@pytest.mark.parametrize('legacy', [False, True])
def test_claim_and_each_matched_receipt_keep_their_own_clock(timeline, monkeypatch, legacy):
    store, now, member, thread = timeline
    commands = Commands(store, current_day=lambda: '2026-11-26')
    with store.write(OWNER) as tx:
        cid = commands._insert(tx, OWNER, member, {'trade_day':'2026-11-26'}, 'r',
                               {'kind':'SOCIAL', 'text':'询'}, T+200)
        add_message(tx, thread, 'command:'+cid, occurred=T+4, received=T+4, direction='out')
    # Isolate dispatch timing from pricing policy. The transaction, physical lock and receipt path are real.
    monkeypatch.setattr(commands, '_scope_gate', lambda *args, **kwargs: None)
    now[0] = T+.5
    claim = commands.claim(OWNER, cid)
    assert claim['dispatch_claimed_at'] == now[0]
    now[0] += .25
    assert commands.claim(OWNER, cid) is None
    if legacy:
        with store.write(OWNER) as tx:
            result = json.loads(tx.execute('SELECT result_json FROM xj2_command WHERE command_id=?',(cid,)).fetchone()[0])
            result.pop('dispatch_claimed_at')
            tx.execute('UPDATE xj2_command SET result_json=? WHERE command_id=?',(json.dumps(result),cid))
    args = dict(account_uid='account', peer_uid='peer', content_hash=claim['content_hash'], status='UNKNOWN')
    now[0] = T+1.375
    with pytest.raises(InvalidFact):
        commands.receipt(OWNER, cid, **{**args, 'account_uid':'somebody-else'}, evidence='foreign')
    for offset, proof in ((2.25,'proof-a'), (4.875,'proof-b'), (8,'proof-a')):
        now[0] = T+offset
        commands.receipt(OWNER, cid, **args, evidence=proof)
    command, = steps(store, '发送命令')
    assert command['cost_ms'] == (None if legacy else 500)
    receipts = steps(store, '发送回执')
    assert [s['cost_ms'] for s in receipts] == ([2250,4875] if legacy else [1750,4375])
    assert all(('建单' if legacy else '领取') in s['cost_label'] for s in receipts)
    assert steps(store, '消息已落库')[0]['cost_ms'] is None
