"""Trusted oversized manual native message: isolated end-to-end control gate."""
from tests.tls_material import ready_collector
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from relay.collector_bridge import CollectorBridge
from relay.protocol import Binding, Codec, envelope
from relay.qtrade_native_port import QTradeNativePort
from server.file_gateway_transport import FileGatewayTransport
from server.negotiation.runtime import Inbox
from server.receiver_ledger import ReceiverLedger
from tests.acceptance.test_remediation_backend_20261102 import setup, submit
from tests.cutover.file_gateway_fakes import Gateway


def test_trusted_oversize_manual_pauses_before_content_rejection_and_replay_cannot_repause(tmp_path):
    store, service, clock = setup(tmp_path / 'business')
    cid = submit(service)[0]['command_id']
    command = service.commands_core.get('owner', cid)
    binding = Binding('owner', 'account', 'workbench', b'0123456789abcdef', b'x' * 32)
    gateway = Gateway()
    backend = FileGatewayTransport(binding, gateway.client('up'), gateway.client('down'),
        tmp_path / 'backend.db', role='service', clock=clock)
    collector = ready_collector(FileGatewayTransport(binding, gateway.client('down'), gateway.client('up'),
        tmp_path / 'collector.db', role='collector', clock=clock))
    ledger = ReceiverLedger(tmp_path / 'receiver.db', binding, clock=clock)
    native_sends = []
    def native_send(value):
        native_sends.append(value['command_id'])
        pytest.fail('A trusted human takeover must prevent the queued native send')
    bridge = ready_collector(CollectorBridge(ledger=ledger, adapters={'oss': collector},
        native_send=native_send, native_reconcile=lambda value: None))
    native_store = SimpleNamespace(list_accounts=lambda **kwargs: [
        {'id': 'synthetic-slot', 'self_uid': 'account', 'channel': 'qidian'}])
    native_store.native_identity=lambda account:{"epoch":0,"outbox_seq":0}
    port = QTradeNativePort(binding=binding, store=native_store, bus=object(), loop=None,
                           legacy_inbox_disabled=lambda: True, identity_epoch=0)
    body = json.loads(command['body_json'])
    wire = dict(command_id=cid, owner_user_id='owner', account_uid='account', workbench_id='workbench',
        peer_id='peer', kind='send_text', op='send_text', text=body['text'],
        content_hash=command['content_hash'], control_version=1, expires_at=clock() + 120,
        transport='oss', business_version='2.2', source_watermark=0, dispatch_watermark=0,
        account_epoch=command['account_epoch'])
    assert backend.send(wire)['status'] == 'accepted'
    native = dict(account_id='synthetic-slot', channel='qidian', session_id='synthetic-slot:peer',
        ext_msg_id='trusted-oversize-native', dir='out', text='x' * 20001, ts_ms=clock() * 1000)
    normalized = port.normalize_native_message(native, live=True)
    assert normalized['historical'] is False and len(normalized['text']) == 20001
    sequence = bridge.publish_native(normalized)
    control = ledger.event_control(normalized['event_id'])
    assert sequence and control['manual_fence_id'] and control['manual_fence_version'] >= 1
    incoming = backend.poll()
    events = [item['envelope'] for item in incoming if item['envelope']['kind'] == 'event']
    assert len(events) == 1
    frame = events[0]
    assert frame['manual_fence_id'] == control['manual_fence_id']
    assert len(frame['payload']['text']) == 20001
    # Transport poll already unpacked the signed Codec envelope; recheck it
    # explicitly so this test never lends authority to an untrusted payload.
    codec = Codec(binding, clock=clock)
    frame = codec.unpack(codec.pack(frame))
    with pytest.raises(ValueError, match='Invalid raw message'):
        Inbox(service, None).apply(binding, frame)
    bridge.run_once()
    receiver_result = ledger.reconcile(wire, lambda value: pytest.fail('Never query an unexecuted native send'))
    assert receiver_result['status'] == 'cancelled' and native_sends == []
    assert store.messages('owner', command['thread_id']) == [], 'The 20,000 character content limit must remain intact'
    with store.db.transaction(write=False) as tx:
        member = dict(store._member(tx, 'owner', command['member_id']))
        applied = tx.execute("SELECT COUNT(*) AS n FROM xj2_audit WHERE owner_id=? AND kind='native_manual_control'",
                             ('owner',)).fetchone()['n']
    print(json.dumps({'body_length': 20001, 'receiver_state': receiver_result['status'],
        'native_sends': len(native_sends), 'server_send_allowed': member['send_allowed'],
        'manual_control_audits': applied}))
    assert member['send_allowed'] == 0, 'Trusted manual control must persist before rejecting its oversized content'
    assert applied > 0
    assert not service.commands_core.execution_permission('owner', cid)
    assert service.commands_core.claim('owner', cid) is None

    store.set_sending('owner', True, member_id=command['member_id'])
    with store.db.transaction(write=False) as tx:
        resumed = dict(store._member(tx, 'owner', command['member_id']))
    for same_event in (True, False):
        replay = deepcopy(frame)
        if not same_event:
            replay['payload']['event_id'] += '-new-transport-event'
            replay['payload']['source_seq'] += 1
            replay = envelope(binding, 'event', replay['payload'],
                message_id=replay['payload']['event_id'], peer_id=frame['peer_id'],
                created_at=clock(), expires_at=clock() + 300)
            replay.update(control)
        verified = codec.unpack(codec.pack(replay))
        # Reconstruct Inbox as after restart: durable event/native claims must
        # preserve explicit resume, even though body storage continues to fail.
        with pytest.raises(ValueError, match='Invalid raw message'):
            Inbox(service, None).apply(binding, verified)
        with store.db.transaction(write=False) as tx:
            current = store._member(tx, 'owner', command['member_id'])
            assert current['send_allowed'] == 1
            assert current['control_version'] == resumed['control_version']
        assert store.messages('owner', command['thread_id']) == []
    assert native_sends == []
