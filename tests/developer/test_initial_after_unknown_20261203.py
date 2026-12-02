"""Explicit initial RFQs after uncertainty and expiry; offline protocol/business tests."""
import json
import time
from types import SimpleNamespace

import pytest
from relay.protocol import Binding, Codec, envelope
from server.negotiation.application_store import ApplicationStore
from server.negotiation.runtime import Dispatcher, Inbox
from server.negotiation.service import Inquiry

OWNER = 'initial-recovery-test'
UID = '880000081'
PEER = '880000082'
WB = 'initial-recovery-workbench'

class Clock:
    def __init__(self): self.now = time.time()
    def __call__(self): return self.now

class Transport:
    def __init__(self, clock):
        self.clock, self.sent, self.incoming, self.acks = clock, [], [], []
        self.binding = Binding(OWNER, UID, WB, b's'*32, b'h'*32)
        self.adapter = SimpleNamespace(binding=self.binding, context_id='ctx', context_ready=True,
            managed_claim=True, readiness_guard=lambda: True,
            catalog=lambda: {'account_uid': UID, 'capabilities': ['negotiation-v22-watermark']},
            poll=lambda limit: list(self.incoming), ack=self.ack)
        self.adapters = {(OWNER, UID, 'oss'): self.adapter}
    def ack(self, token):
        self.acks.append(token)
        self.incoming[:] = [r for r in self.incoming if r['source_token'] != token]
    def result(self, wire, status):
        return {**{k: wire[k] for k in ('command_id','account_uid','peer_id','content_hash')},
                'status': status, 'evidence': 'synthetic-' + status}
    def send(self, wire):
        self.sent.append(dict(wire))
        return {**self.result(wire, 'sent'), 'native_id': 'native-' + wire['command_id'],
                'executed_at': self.clock()}
    def reconcile(self, wire): return self.result(wire, 'unknown')
    def cancel(self, wire): return self.result(wire, 'unknown')

@pytest.fixture
def site(tmp_path):
    clock = Clock()
    repo = ApplicationStore('sqlite:///' + str(tmp_path/'business.db'), initialize=True, clock=clock)
    repo.bind_account(OWNER, UID, WB)
    repo.save_preferences(OWNER, {'context_id':'ctx','context_version':10,'context_ready':True,'context_epoch':7})
    service = Inquiry(repo)
    transport = Transport(clock)
    return SimpleNamespace(repo=repo, service=service, cmd=service.commands_core, clock=clock,
                           transport=transport, dispatch=Dispatcher(service, transport))

def item(code='SYN-NEW', peers=None):
    return dict(code=code, name='Synthetic ' + code, our_side='BUY', volume_wan='1000',
                opening_yield_pct='2.50', limit_yield_pct='2.00', step_bp='2',
                pricing_basis='absolute', peer_ids=peers or [PEER])

def initial(s, request='fresh-request', code='SYN-NEW'):
    return s.service.send_direct(OWNER, request, [item(code)])['commands'][0]['command_id']

def old_unknown(s):
    old = initial(s, 'old-request', 'SYN-OLD')
    assert s.cmd.claim(OWNER, old)
    wire = s.dispatch._wire(OWNER, s.cmd.get(OWNER, old))
    s.cmd.receipt(OWNER, old, account_uid=UID, peer_uid=PEER, content_hash=wire['content_hash'],
                  status='UNKNOWN', evidence='synthetic-unknown')
    return old

def expire_unclaimed(s, cid):
    s.clock.now = s.cmd.get(OWNER, cid)['expires_at'] + 1
    # This is the normal expiry path, not direct ledger mutation.
    Dispatcher(s.service, None).run_once()
    row = s.cmd.get(OWNER, cid)
    assert row['state'] == 'CANCELLED'
    assert json.loads(row['result_json']) == {'reason':'EXPIRED_BEFORE_DISPATCH'}
    with s.repo.db.transaction(write=False) as tx:
        assert not tx.execute('SELECT member_id FROM xj2_peer WHERE pending_command_id=?', (cid,)).fetchone()
    return row

def incoming(s, event='after-expiry', seq=19):
    payload = dict(event_id=event, peer_id=PEER, direction='in', kind='message', text='synthetic inbound',
        channel='qidian', type='text', native_account_uid=UID, native_message_id='native-'+event,
        ext_msg_id='native-'+event, source_seq=seq, occurred_at=s.clock())
    env = envelope(s.transport.binding, 'event', payload, message_id=event, peer_id=PEER,
                   created_at=s.clock(), expires_at=s.clock()+60)
    codec = Codec(s.transport.binding, clock=s.clock)
    s.transport.incoming.append({'source_token':event, 'envelope':codec.unpack(codec.pack(env))})
    return event

def test_initial_dispatches_after_same_thread_unknown_without_resending_it(site):
    s=site;old=old_unknown(s);frozen=s.cmd.get(OWNER,old)['result_json']
    cid=initial(s)
    for _ in range(3): s.dispatch.run_once()
    assert s.cmd.get(OWNER,cid)['state']=='SENT'
    assert [w['command_id'] for w in s.transport.sent]==[cid]
    assert s.cmd.get(OWNER,old)['state']=='UNKNOWN'
    assert s.cmd.get(OWNER,old)['result_json']==frozen
    assert initial(s)==cid
    s.dispatch.run_once()
    assert len(s.transport.sent)==1

def test_initial_execution_permission_uses_the_same_explicit_exception(site):
    s=site;old_unknown(s);cid=initial(s)
    assert s.cmd.claim(OWNER,cid) is not None
    assert s.cmd.execution_permission(OWNER,cid) is True

def test_pending_is_serialized_and_then_initial_continues_when_unknown(site):
    s=site;old=initial(s,'old','SYN-OLD');assert s.cmd.claim(OWNER,old)
    cid=initial(s)
    assert s.cmd.claim(OWNER,cid) is None
    wire=s.dispatch._wire(OWNER,s.cmd.get(OWNER,old))
    s.cmd.receipt(OWNER,old,account_uid=UID,peer_uid=PEER,content_hash=wire['content_hash'],status='UNKNOWN',evidence='synthetic')
    s.dispatch.run_once()
    assert s.cmd.get(OWNER,cid)['state']=='SENT'
    assert len(s.transport.sent)==1

def test_different_epoch_unknown_is_not_bypassed(site):
    s=site;old_unknown(s);s.repo.save_preferences(OWNER,{'context_epoch':8})
    cid=initial(s)
    assert s.cmd.claim(OWNER,cid) is None
    assert not s.transport.sent

def test_expired_cancelled_initial_allows_a_fresh_same_bond_request(site):
    s=site;old=old_unknown(s);cancelled=initial(s,'expired','SYN-RESTART')
    before=expire_unclaimed(s,cancelled)
    # Retrying the cancelled HTTP request cannot silently resurrect its command.
    assert initial(s,'expired','SYN-RESTART')==cancelled
    cid=initial(s,'explicit-new-request','SYN-RESTART')
    assert cid!=cancelled
    s.dispatch.run_once()
    assert s.cmd.get(OWNER,cid)['state']=='SENT'
    assert [w['command_id'] for w in s.transport.sent]==[cid]
    assert s.cmd.get(OWNER,cancelled)==before
    assert s.cmd.get(OWNER,old)['state']=='UNKNOWN'

def test_cancelled_initial_does_not_block_new_bond_or_manual_send(site):
    s=site;old=old_unknown(s);cid=initial(s,'expired','SYN-EXPIRED');before=expire_unclaimed(s,cid)
    new=initial(s,'new','SYN-NEXT');s.dispatch.run_once()
    assert s.cmd.get(OWNER,new)['state']=='SENT'
    manual=s.service.manual_send(OWNER,PEER,'synthetic fresh manual','manual-new')['command_id']
    s.dispatch.run_once()
    assert s.cmd.get(OWNER,manual)['state']=='SENT'
    assert [w['command_id'] for w in s.transport.sent]==[new,manual]
    assert s.cmd.get(OWNER,cid)==before
    assert s.cmd.get(OWNER,old)['state']=='UNKNOWN'

def test_cancelled_initial_does_not_block_incoming_persistence_ack_or_dedup(site):
    s=site;old_unknown(s);cid=initial(s,'expired','SYN-EXPIRED');before=expire_unclaimed(s,cid)
    event=incoming(s);inbox=Inbox(s.service,s.transport)
    assert inbox.poll_once()==1 and s.transport.acks==[event]
    incoming(s);assert inbox.poll_once()==1
    with s.repo.db.transaction(write=False) as tx:
        rows=tx.execute('SELECT * FROM xj2_message WHERE event_id=?',(event,)).fetchall()
        assert len(rows)==1 and rows[0]['direction']=='in'
        thread=s.repo._thread(tx,OWNER,rows[0]['thread_id'])
        assert thread['source_watermark']==19
    assert not s.repo.quarantined(OWNER)
    assert s.cmd.get(OWNER,cid)==before and not s.transport.sent

def test_real_active_round_is_not_restarted(site):
    from server.negotiation.prices import InvalidFact
    s=site;cid=initial(s);s.dispatch.run_once();assert s.cmd.get(OWNER,cid)['state']=='SENT'
    with pytest.raises(InvalidFact):initial(s,'another-request')
    assert len(s.transport.sent)==1


def test_unknown_original_round_is_not_implicitly_archived(site):
    from server.negotiation.prices import InvalidFact
    s=site;old=old_unknown(s)
    with pytest.raises(InvalidFact):initial(s,'must-not-replace-unknown','SYN-OLD')
    assert s.cmd.get(OWNER,old)['state']=='UNKNOWN'
    with s.repo.db.transaction(write=False) as tx:
        assert not s.repo._group(tx,OWNER,s.cmd.get(OWNER,old)['group_id'])['archived']

def test_expired_round_retirement_rolls_back_when_new_insert_fails(site,monkeypatch):
    from server.negotiation.prices import InvalidFact
    s=site;cid=initial(s,'expired','SYN-RESTART');before=expire_unclaimed(s,cid)
    with s.repo.db.transaction(write=False) as tx:group=dict(s.repo._group(tx,OWNER,before['group_id']))
    def reject(*args,**kwargs):raise InvalidFact('synthetic new insertion failure')
    monkeypatch.setattr(s.cmd,'_insert',reject)
    with pytest.raises(InvalidFact,match='insertion failure'):initial(s,'new-attempt','SYN-RESTART')
    with s.repo.db.transaction(write=False) as tx:
        assert dict(s.repo._group(tx,OWNER,before['group_id']))==group
    assert s.cmd.get(OWNER,cid)==before and not s.transport.sent

def test_partial_group_with_delivered_recipient_is_not_auto_archived(site):
    from server.negotiation.prices import InvalidFact
    s=site;other='880000083'
    batch=s.service.send_direct(OWNER,'mixed',[item('SYN-MIXED',[PEER,other])])
    first=next(c['command_id'] for c in batch['commands'] if c['peer_id']==other)
    cancelled=next(c['command_id'] for c in batch['commands'] if c['peer_id']==PEER)
    assert s.cmd.claim(OWNER,first)
    row=s.cmd.get(OWNER,first)
    s.cmd.receipt(OWNER,first,account_uid=UID,peer_uid=other,content_hash=row['content_hash'],status='SENT',
                  evidence='synthetic-delivered',native_id='native-mixed',occurred_at=s.clock())
    expire_unclaimed(s,cancelled)
    with pytest.raises(InvalidFact):initial(s,'fresh-same-mixed','SYN-MIXED')
    with s.repo.db.transaction(write=False) as tx:
        assert not s.repo._group(tx,OWNER,row['group_id'])['archived']
    assert s.cmd.get(OWNER,first)['state']=='SENT'

def test_initial_preserves_its_kind_and_quote_scope_after_unknown(site):
    s=site;old_unknown(s);cid=initial(s);s.dispatch.run_once()
    row=s.cmd.get(OWNER,cid);body=json.loads(row['body_json'])
    assert body['kind']=='INITIAL' and body['scope_prices']
    assert s.transport.sent[0]['kind']=='send_text'
    with s.repo.db.transaction(write=False) as tx:
        assert s.repo._member(tx,OWNER,row['member_id'])['send_allowed']

def test_cancelled_old_http_key_never_sends_after_restarting_application(site):
    s=site;cid=initial(s,'expired','SYN-RESTART');before=expire_unclaimed(s,cid)
    service=Inquiry(s.repo);dispatcher=Dispatcher(service,s.transport)
    same=service.send_direct(OWNER,'expired',[item('SYN-RESTART')])['commands'][0]['command_id']
    assert same==cid;dispatcher.run_once()
    assert not s.transport.sent and s.cmd.get(OWNER,cid)==before
    fresh=service.send_direct(OWNER,'after-restart',[item('SYN-RESTART')])['commands'][0]['command_id']
    dispatcher.run_once()
    assert [v['command_id'] for v in s.transport.sent]==[fresh]


def test_real_send_direct_http_path_dispatches_initial_after_unknown(tmp_path):
    from tests.cutover.test_direct_rfq_send import desk, send, item as http_item, OWNER as http_owner
    with desk(tmp_path) as (app,client,transport):
        service=app.state.inquiry;cmd=service.commands_core;dispatch=Dispatcher(service,transport)
        old_response=send(client,[http_item('SYN-HTTP-OLD')],request='http-old')
        old=old_response.json()['data']['commands'][0]['command_id'];assert cmd.claim(http_owner,old)
        wire=dispatch._wire(http_owner,cmd.get(http_owner,old))
        cmd.receipt(http_owner,old,account_uid=wire['account_uid'],peer_uid=wire['peer_id'],
            content_hash=wire['content_hash'],status='UNKNOWN',evidence='synthetic-http-unknown')
        response=send(client,[http_item('SYN-HTTP-NEW')],request='http-new')
        assert response.status_code==200 and response.json()['data']['commands'][0]['status']=='queued'
        cid=response.json()['data']['commands'][0]['command_id'];dispatch.run_once()
        receipt=client.get('/api/im/receipts/'+cid)
        assert receipt.status_code==200 and receipt.json()['data']['status']=='sent'
        assert [v['command_id'] for v in transport.sent]==[cid]
        assert send(client,[http_item('SYN-HTTP-NEW')],request='http-new').json()==response.json()
        dispatch.run_once();assert len(transport.sent)==1 and cmd.get(http_owner,old)['state']=='UNKNOWN'

def test_expired_initial_replacement_remains_atomic_with_http_retries(tmp_path):
    from tests.cutover.test_direct_rfq_send import desk, send, item as http_item, OWNER as http_owner
    with desk(tmp_path) as (app,client,transport):
        service=app.state.inquiry;cmd=service.commands_core
        response=send(client,[http_item('SYN-HTTP-RESTART')],request='http-expired')
        cid=response.json()['data']['commands'][0]['command_id']
        with service.repo.write(http_owner) as tx:
            # Simulate only elapsed time; use the actual local expiry transition.
            tx.execute('UPDATE xj2_command SET expires_at=? WHERE command_id=?',(time.time()-1,cid))
        Dispatcher(service,None).run_once()
        assert client.get('/api/im/receipts/'+cid).json()['data']['reason']=='EXPIRED_BEFORE_DISPATCH'
        fresh=send(client,[http_item('SYN-HTTP-RESTART')],request='http-restart')
        assert fresh.status_code==200,fresh.text
        new=fresh.json()['data']['commands'][0]['command_id'];assert new!=cid
        dispatch=Dispatcher(service,transport);dispatch.run_once()
        assert [v['command_id'] for v in transport.sent]==[new]
        assert cmd.get(http_owner,cid)['state']=='CANCELLED'
        assert client.get('/api/im/receipts/'+new).json()['data']['status']=='sent'


def test_replaced_expired_round_keeps_receiving_and_never_replays_old_key(site):
    s=site;old_unknown(s);cancelled=initial(s,'old-expired','SYN-RETRY');before=expire_unclaimed(s,cancelled)
    fresh=initial(s,'new-authorized','SYN-RETRY');s.dispatch.run_once()
    assert s.cmd.get(OWNER,fresh)['state']=='SENT'
    assert initial(s,'old-expired','SYN-RETRY')==cancelled
    s.dispatch.run_once();assert [v['command_id'] for v in s.transport.sent]==[fresh]
    token=incoming(s,'inbound-after-replacement',27)
    assert Inbox(Inquiry(s.repo),s.transport).poll_once()==1
    assert s.transport.acks==[token]
    with s.repo.db.transaction(write=False) as tx:
        rows=tx.execute('SELECT * FROM xj2_message WHERE event_id=?',(token,)).fetchall()
        assert len(rows)==1 and rows[0]['direction']=='in'
        assert rows[0]['thread_id']==before['thread_id']==s.cmd.get(OWNER,fresh)['thread_id']
        assert s.repo._group(tx,OWNER,before['group_id'])['archived']
    assert not s.repo.quarantined(OWNER) and s.cmd.get(OWNER,cancelled)==before
