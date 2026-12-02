"""2026-11-30 review fixes: relay protocol, collector bridge and institution storage."""
from tests.tls_material import ready_collector
import base64
import http.client
import json
import logging
import sqlite3

import pytest

from relay import protocol
from relay.collector_bridge import CollectorBridge
from relay.protocol import Binding, Codec, EnvelopeRejected, envelope, validate_command
from server.receiver_ledger import ReceiverLedger

NOW = 1_800_000_000
B = Binding('synthetic-review-owner', 'synthetic-review-account', 'synthetic-review-workbench', b'k' * 32, b's' * 32)


def command(**changes):
    return {'kind': 'send_text', 'op': 'send_text', 'account_epoch': 0, 'source_watermark': 0, 'business_version': '2.2', 'command_id': 'review-command', 'owner_user_id': B.owner_user_id, 'account_uid': B.account_uid,
            'workbench_id': B.workbench_id, 'peer_id': 'review-peer', 'content_hash': 'a' * 64,
            'control_version': 1, 'expires_at': NOW + 120, 'text': 'synthetic authorized text',
            'transport': 'oss', **changes}


def wire(payload, *, created=NOW, expires=None):
    return envelope(B, 'command', payload, message_id=payload['command_id'], command_id=payload['command_id'],
                    peer_id=payload['peer_id'], content_hash=payload['content_hash'], control_version=1,
                    created_at=created, expires_at=payload['expires_at'] if expires is None else expires)


class Store:
    def execution_gate(self, command):
        from contextlib import nullcontext
        return nullcontext(True)

    def __init__(self, path):
        self.path = path
        self.source_highwater = 0


class Downlink:
    background_errors = {}
    """Collector-side uplink/downlink double; durable work is still the real receiver ledger."""
    polls_downlink = True
    role = 'collector'
    background_errors = ()

    def __init__(self, path, rows=(), poll_error=None):
        self.binding, self.store = B, Store(path)
        self.rows, self.poll_error = list(rows), poll_error
        self.acked, self.receipts = [], []

    def poll(self, limit=50, *, control_intake=False):
        if self.poll_error is not None:
            raise self.poll_error
        return [{'envelope': env, 'source_token': 'token-' + env['message_id']} for env in self.rows]

    def ack(self, source_token):
        self.acked.append(source_token)

    def queue_receipt(self, command, outcome):
        validate_command(command, B)
        self.receipts.append((command['command_id'], outcome['status'], outcome['evidence']))

    def flush_publications(self, limit=50):
        pass

    def flush_events(self, limit=50):
        pass


def bridge(tmp_path, clock, adapter):
    ledger = ReceiverLedger(tmp_path / 'receiver.db', B, clock=lambda: clock[0])
    sends = []
    def send(value):
        sends.append(value['command_id'])
        return {'status': 'sent', 'evidence': 'synthetic native receipt', 'native_id': 'native-1'}
    item = ready_collector(CollectorBridge(ledger=ledger, adapters={'oss': adapter}, native_send=send,
                           native_reconcile=lambda value: None))
    return item, sends


# Item 8: the protocol has one route; a retired route never becomes a poison input.

@pytest.mark.parametrize('transport', ['mail', 'smtp', None])
def test_command_and_reset_accept_only_the_oss_route(transport):
    with pytest.raises(EnvelopeRejected):
        validate_command(command(transport=transport), B)
    reset = {'reset_id': 'reset-1', 'owner_user_id': B.owner_user_id, 'workbench_id': B.workbench_id,
             'account_uid': B.account_uid, 'binding_version': 1, 'expected_account_epoch': 0,
             'account_epoch': 1, 'transport': transport, 'phase': 'request'}
    reset['request_hash'] = protocol.session_reset_hash(reset)
    with pytest.raises(EnvelopeRejected, match='TRANSPORT'):
        protocol.validate_session_reset(reset, B)
    validate_command(command(), B)


def test_staged_retired_route_command_is_rejected_acked_without_rerouting_a_receipt(tmp_path):
    clock = [NOW]
    adapter = Downlink(tmp_path / 'collector.db', [wire(command(transport='mail'))])
    item, sends = bridge(tmp_path, clock, adapter)
    result = item.run_once()
    assert result['errors'] == ['COMMAND_VALIDATION_REJECTED']
    assert adapter.acked == ['token-review-command'] and sends == []
    assert adapter.receipts == []  # No fabricated current-route receipt for an unsupported carrier.
    adapter.rows = []
    assert item.run_once() == {'processed': 0, 'errors': []}


# Item 9: clock skew is retried; expired input receives a terminal failed receipt.

def test_envelope_ahead_of_clock_stays_unacked_with_time_ahead_code(tmp_path):
    clock = [NOW]
    adapter = Downlink(tmp_path / 'collector.db', [wire(command(expires_at=NOW + 600), created=NOW + 300)])
    item, sends = bridge(tmp_path, clock, adapter)
    result = item.run_once()
    assert result['errors'] == ['ENVELOPE_TIME_AHEAD']
    assert adapter.acked == [] and adapter.receipts == [] and sends == []
    clock[0] = NOW + 300
    assert item.run_once()['errors'] == []
    assert sends == ['review-command'] and adapter.acked == ['token-review-command']


def test_download_ahead_of_clock_is_reported_as_time_ahead(tmp_path):
    adapter = Downlink(tmp_path / 'collector.db', poll_error=protocol.EnvelopeNotReady('ENVELOPE_TIME_AHEAD'))
    item, _ = bridge(tmp_path, [NOW], adapter)
    assert item.run_once()['errors'] == ['ENVELOPE_TIME_AHEAD']


def test_expired_command_is_settled_failed_never_executed(tmp_path):
    clock = [NOW + 500]
    adapter = Downlink(tmp_path / 'collector.db', [wire(command())])
    item, sends = bridge(tmp_path, clock, adapter)
    assert item.run_once() == {'processed': 1, 'errors': []}
    assert sends == []
    assert adapter.receipts == [('review-command', 'failed', 'command-expired-before-execution')]
    assert adapter.acked == ['token-review-command']


@pytest.mark.parametrize('lifetime,accepted', [(7 * 86400, True), (7 * 86400 + 0.5, True), (8 * 86400, False)])
def test_envelope_lifetime_is_bounded_by_the_longest_producer_ttl(lifetime, accepted):
    data = envelope(B, 'event', {'text': 'x'}, message_id='event-1', peer_id='review-peer',
                    created_at=NOW, expires_at=NOW + lifetime)
    codec = Codec(B, clock=lambda: NOW)
    if accepted:
        codec._validate(data)
    else:
        with pytest.raises(EnvelopeRejected, match='LIFETIME'):
            codec._validate(data)


def test_split_validation_keeps_round_trip_and_rejection_types():
    codec = Codec(B, clock=lambda: NOW)
    data = wire(command())
    assert codec.unpack(codec.pack(data)) == data
    with pytest.raises(protocol.EnvelopeExpired):
        Codec(B, clock=lambda: NOW + 121)._validate(data)
    with pytest.raises(EnvelopeRejected, match='命令与信封身份不符'):
        codec._validate({**data, 'peer_id': 'other-peer'})


# Item 11: one WeChat peer encoding shared by native port, capture and collector.

def test_wechat_peer_encoding_is_shared():
    from relay import wechat_capture
    from relay.qtrade_native_port import QTradeNativePort
    port = object.__new__(QTradeNativePort)
    port.channel = 'wechat'
    native = 'room-01@chatroom'
    expected = 'wxpeer-' + base64.urlsafe_b64encode(native.encode()).decode().rstrip('=')
    assert protocol.wechat_peer(native) == wechat_capture.peer_for(native) == port._relay_peer(native) == expected
    assert port._native_peer(expected) == native


def test_tcp_target_override_is_one_helper_for_egress_and_pinned_dns(monkeypatch):
    from relay import file_gateway_connection, site_egress
    dialed = []
    def create_connection(address, *args, **kwargs):
        dialed.append(address)
        raise OSError('synthetic no network')
    monkeypatch.setattr(http.client.socket, 'create_connection', create_connection)
    route = site_egress.Destination('its-relay.yingmi.cn', '192.0.2.7', site_egress.PASSTHROUGH_PORTS['its-relay.yingmi.cn'])
    connection = site_egress.SiteHTTPSConnection('its-relay.yingmi.cn', route=route)
    with pytest.raises(OSError):
        connection.connect()
    opener = file_gateway_connection.pinned_opener({'base_url': 'https://relay.example.invalid', 'hostname': 'relay.example.invalid',
                                                    'addresses': ['198.51.100.9']})
    handler = next(h for h in opener.handlers if type(h).__name__ == 'HTTP')
    pinned = []
    monkeypatch.setattr(handler, 'do_open', lambda factory, request, **kw: pinned.append(factory('relay.example.invalid')))
    handler.http_open(None)
    with pytest.raises(OSError):
        pinned[0].connect()
    assert dialed == [('192.0.2.7', 50443), ('198.51.100.9', 80)]


# Item 2: collector diagnostics ride the directory heartbeat as an optional field.

def test_directory_catalog_sanitizes_optional_collector_status(tmp_path):
    from relay.gateway_paths import CONTRACT, account_paths
    from relay.institution_directory import InstitutionDirectory
    from relay.gateway_paths import InstitutionKeys
    from relay.file_gateway import GatewayAuth
    keys = InstitutionKeys.from_auth(GatewayAuth('synthetic-key', b'0123456789abcdef'))
    directory = InstitutionDirectory(tmp_path / 'directory.db', keys, clock=lambda: NOW)
    def item(uid, status):
        value = {'account_id': 'slot-' + uid, 'account_uid': uid, 'channel': 'qidian', 'online': True,
                 'paths': account_paths('wb-1', uid)}
        if status is not None:
            value['collector_status'] = status
        return value
    payload = {'contract': CONTRACT, 'op': 'directory', 'revision': 1, 'updated_at': NOW, 'accounts': [
        item('uid-a', {'state': 'degraded', 'checked_at': NOW - 1, 'errors': ['NATIVE_FLUSH_FAILED:OSError', 'bad code!', 7]}),
        item('uid-b', 'not-a-dict'), item('uid-c', None)]}
    assert directory.put({'owner_user_id': keys.owner_id, 'workbench_id': 'wb-1', 'account_uid': 'directory',
                          'kind': 'manifest', 'payload': payload})
    accounts = {row['account_uid']: row for row in directory.catalog()['workbenches'][0]['accounts']}
    assert accounts['uid-a']['collector_status'] == {'state': 'degraded', 'checked_at': NOW - 1,
                                                    'errors': ['NATIVE_FLUSH_FAILED:OSError']}
    assert accounts['uid-b']['collector_status'] == {'state': 'unknown', 'errors': [], 'checked_at': None}
    assert 'collector_status' not in accounts['uid-c']


# Item 14: attachment lookup and prune use a media index, migrated from old archives.

def history(native, sha, stamp):
    return {'contract': 'its-relay-path-v1', 'op': 'history', 'items': [{
        'native_id': native, 'peer_id': 'review-peer', 'direction': 'in', 'occurred_at': stamp, 'text': 'x',
        'type': 'file', 'session_kind': 'private',
        'media': [{'sha256': sha, 'name': 'a.bin', 'size': 3, 'mime': 'application/octet-stream', 'state': 'ready'}]}]}


def chunk(sha, raw):
    return {'contract': 'its-relay-path-v1', 'op': 'media_chunk', 'sha256': sha, 'size': len(raw), 'position': 0,
            'chunks': 1, 'data': base64.b64encode(raw).decode()}


def test_archive_media_lookup_uses_index_and_prune_keeps_it_consistent(tmp_path):
    import hashlib
    from relay.institution_archive import InstitutionArchive
    clock = [NOW]
    archive = InstitutionArchive(tmp_path / 'archive', clock=lambda: clock[0])
    raw = b'abc'; sha = hashlib.sha256(raw).hexdigest()
    scope = {'workbench_id': 'wb-1', 'account_uid': 'uid-a'}
    archive.accept({**scope, 'payload': history('n-1', sha, NOW - 10)})
    archive.accept({**scope, 'payload': chunk(sha, raw)})
    assert archive.media('wb-1', 'uid-a', sha).read_bytes() == raw
    with archive.db() as db:
        assert db.execute('SELECT hash FROM ip_archive_media').fetchall()[0][0] == sha
    with pytest.raises(LookupError):
        archive.media('wb-1', 'uid-other', sha)
    clock[0] = NOW + 8 * 86400
    assert archive.prune()['history_removed'] == 1
    with archive.db() as db:
        assert db.execute('SELECT COUNT(*) FROM ip_archive_media').fetchone()[0] == 0


def test_existing_archive_without_index_is_backfilled_once(tmp_path):
    import hashlib
    from relay.institution_archive import InstitutionArchive
    root = tmp_path / 'archive'
    archive = InstitutionArchive(root, clock=lambda: NOW)
    raw = b'abc'; sha = hashlib.sha256(raw).hexdigest()
    archive.accept({'workbench_id': 'wb-1', 'account_uid': 'uid-a', 'payload': history('n-1', sha, NOW - 10)})
    archive.accept({'workbench_id': 'wb-1', 'account_uid': 'uid-a', 'payload': chunk(sha, raw)})
    with sqlite3.connect(root / 'archive.db') as db:
        db.execute('DROP TABLE ip_archive_media')
        db.execute('DROP TABLE ip_archive_meta')
    reopened = InstitutionArchive(root, clock=lambda: NOW)
    assert reopened.media('wb-1', 'uid-a', sha).read_bytes() == raw
    with reopened.db() as db:
        assert db.execute('SELECT COUNT(*) FROM ip_archive_media').fetchone()[0] == 1


# Item 23: per-request HTTP timing is DEBUG; INFO keeps business stages only.

def test_http_timing_is_debug_only(caplog):
    from tests.cutover.file_gateway_fakes import Gateway
    caplog.set_level(logging.INFO, logger='xunjia.timing')
    Gateway().client('up').upload('own.bin', b'own')
    assert [r for r in caplog.records if r.name == 'xunjia.timing'] == []
    caplog.set_level(logging.DEBUG, logger='xunjia.timing')
    Gateway().client('up').upload('own.bin', b'own')
    assert [json.loads(r.message)['stage'] for r in caplog.records if r.name == 'xunjia.timing'] == ['http_started', 'http_completed']


def test_relay_sources_have_no_utf8_bom():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / 'relay'
    assert [p.name for p in sorted(root.glob('*.py')) if p.read_bytes().startswith(b'\xef\xbb\xbf')] == []


# Item 12: the QA stage bridge upstream is configuration, not a fixed literal.

def test_stage_bridge_upstream_is_configurable(tmp_path, monkeypatch):
    import hashlib
    from relay import dify_stage_bridge as module
    from tests.cutover.test_dify_stage_bridge import FAKE_SHIM
    shim = tmp_path / 'shim.py'
    shim.write_text(FAKE_SHIM.replace("BASE='https://dify-test.frontnode.net'", "BASE='https://qa-dify.example.invalid'"))
    loaded = module.load_pinned_shim(module.ShimSource(shim, hashlib.sha256(shim.read_bytes()).hexdigest()))
    with pytest.raises(ValueError, match='UNEXPECTED_INQUIRY_UPSTREAM'):
        module.create_app(loaded)
    with pytest.raises(ValueError, match='UNEXPECTED_INQUIRY_UPSTREAM'):
        module.create_app(loaded, expected_upstream='http://qa-dify.example.invalid')
    assert module.create_app(loaded, expected_upstream='https://qa-dify.example.invalid') is not None
    monkeypatch.setenv(module.UPSTREAM_ENV, 'https://qa-dify.example.invalid')
    assert module.create_app(loaded) is not None
