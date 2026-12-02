"""2026-11-30 server-side integration fixes: FIX plaintext gate, app shutdown/pool, envelope clock
skew and poison rows, OSS-only routing, archive media index, retired group SQL, test isolation."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from collector.qtrade_fix import FixProtocolError, Session
from relay.gateway_paths import CONTRACT
from relay.protocol import Binding, ProtocolError
from server import app as app_module
from server.auth import AuthConfig
from server.receiver_ledger import ReceiverLedger
from server.transports import TransportRouter, TransportUnavailable
from tests.mq_fixtures import MQWire

ROOT = Path(__file__).resolve().parents[2]
B = Binding('owner-a', 'account-a', 'wb-a', b's' * 32, b'h' * 32)
NOW = 1_800_000_000.0
def fixture_auth_config(tmp_path):
    return AuthConfig(sso_secret='synthetic-sso', session_secret='synthetic-session-secret-32-characters', state_dir=str(tmp_path / "state"))


@pytest.fixture
def clean_env(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(('XUNJIA_', 'QB_')):
            monkeypatch.delenv(key, raising=False)


# Item 1: leased-line FIX keeps only the explicit plaintext confirmation gate.

def test_fix_plaintext_has_no_loopback_or_environment_gate(monkeypatch):
    from collector import qtrade_fix
    assert not hasattr(qtrade_fix, 'PLAINTEXT_PASSWORD_ENV')
    monkeypatch.delenv('QT_FIX_ALLOW_PLAINTEXT_PASSWORD_NONPRODUCTION', raising=False)
    def tls(confirmed):
        return Session({'transport': 'tcp', 'plaintext_confirmed': confirmed, 'host': '198.51.100.7',
                        'heartbeat_seconds': 30}, receive=lambda _: None, update=lambda **_: None).tls_context()
    with pytest.raises(FixProtocolError, match='QT_PLAINTEXT_NOT_CONFIRMED'):
        tls(False)
    assert tls(True) is None


# Item 2: pool sizing from the environment, engine and pool closed on shutdown.

@pytest.mark.parametrize('size,idle', [('0', '300'), ('129', '300'), ('x', '300'), ('-1', '300'),
                                       ('16', '0'), ('16', '3601'), ('16', '1.5'), ('16', '')])
def test_pool_environment_rejects_out_of_range_values(size, idle):
    with pytest.raises(ValueError, match='XUNJIA_DB_POOL'):
        app_module._pool_options({'XUNJIA_DB_POOL_SIZE': size, 'XUNJIA_DB_POOL_IDLE_SECONDS': idle})


def test_pool_environment_defaults_and_bounds():
    assert app_module._pool_options({}) == {'max_connections': 16, 'max_idle_seconds': 300}
    assert app_module._pool_options({'XUNJIA_DB_POOL_SIZE': '128', 'XUNJIA_DB_POOL_IDLE_SECONDS': '1'}) == {
        'max_connections': 128, 'max_idle_seconds': 1}


def test_mysql_store_uses_configured_pool(clean_env, monkeypatch, tmp_path):
    import server.negotiation.store as store_module
    calls = []
    real = store_module.Database
    monkeypatch.setattr(store_module, 'Database', lambda url, **kw: calls.append((url, kw)) or real(url, **kw))
    captured = {}
    class Stop(Exception):
        pass
    def stop(store, **_):
        captured['store'] = store
        raise Stop
    monkeypatch.setattr(app_module, '_market_components', stop)
    monkeypatch.setenv('XUNJIA_DB_POOL_SIZE', '4')
    monkeypatch.setenv('XUNJIA_DB_POOL_IDLE_SECONDS', '60')
    url = 'mysql://user:secret@db.invalid/xunjia_business'
    with pytest.raises(Stop):
        app_module.create_app(database_url=url, auth_config=fixture_auth_config(tmp_path), enable_background=False)
    assert calls == [(url, {'max_connections': 4, 'max_idle_seconds': 60})]
    pool = captured['store'].db._pool
    assert pool is not None and pool.max_idle_seconds == 60


def test_invalid_pool_environment_fails_before_store_creation(clean_env, monkeypatch, tmp_path):
    monkeypatch.setenv('XUNJIA_DB_POOL_SIZE', '0')
    with pytest.raises(ValueError, match='XUNJIA_DB_POOL_SIZE'):
        app_module.create_app(database_url='sqlite:///' + str(tmp_path / 'b.sqlite'), auth_config=fixture_auth_config(tmp_path),
                              enable_background=False)


def test_shutdown_closes_engine_and_database_pool(clean_env, tmp_path):
    from server.quote_control import QuoteControl
    app = app_module.create_app(database_url='sqlite:///' + str(tmp_path / 'b.sqlite'), auth_config=fixture_auth_config(tmp_path),
                                enable_background=False, quote_control=QuoteControl(directory=tmp_path / 'quotes'))
    closed = []
    engine = app.state.negotiation_engine
    real_close = engine.close
    engine.close = lambda: (closed.append('engine'), real_close())
    class Pool:
        def close(self):
            closed.append('pool')
    app.state.repository.db._pool = Pool()
    with TestClient(app):
        assert closed == []
    assert closed == ['engine', 'pool']
    real_close()


# Item 3: clock-ahead envelopes, expired downlink commands and poison staged rows.

def cmd(command_id='cmd-1', expires_at=NOW + 600):
    return dict(account_epoch=0, source_watermark=0, business_version='2.2', kind='send_text', op='send_text', command_id=command_id, owner_user_id=B.owner_user_id, account_uid=B.account_uid,
                workbench_id=B.workbench_id, peer_id='peer-a', content_hash='a' * 64, control_version=1,
                expires_at=expires_at, text='合成询价', transport='oss')


def event(name):
    return {'event_id': name, 'peer_id': 'peer-a', 'text': 'synthetic', 'source_message_id': name}


def downloads(transport):
    with transport.store.db() as db:
        return {row['seq']: (row['state'], row['code']) for row in db.execute(
            'SELECT seq,state,code FROM fg_download WHERE scope=? AND state<>? ORDER BY seq', (transport.store.scope, 'EMPTY'))}


def source(transport, identity):
    with transport.store.db() as db:
        return dict(db.execute('SELECT acked,reason FROM tx_source WHERE scope=? AND id=?',
                               (transport.store.scope, identity)).fetchone())


def test_time_ahead_control_does_not_fail_poll_or_block_following_events(tmp_path):
    wire, now = MQWire(), [NOW]
    ahead = wire.transport(B, tmp_path / 'ahead.db', role='collector', clock=lambda: now[0] + 3600)
    collector = wire.transport(B, tmp_path / 'collector.db', role='collector', clock=lambda: now[0])
    service = wire.transport(B, tmp_path / 'service.db', role='service', clock=lambda: now[0])
    ahead.publish_contacts({'account_uid': B.account_uid, 'contacts': []})
    collector.publish_event(event('native-1'))
    rows = service.poll()
    assert [row['envelope']['message_id'] for row in rows] == ['native-1']
    assert list(downloads(service).values())[0] == ('STORED', 'ENVELOPE_TIME_AHEAD')
    issues = service.delivery_diagnostics()['download_issues']
    assert [issue['code'] for issue in issues] == ['ENVELOPE_TIME_AHEAD']
    now[0] += 3600
    service.poll()
    assert service.contacts() == {'account_uid': B.account_uid, 'contacts': []}
    assert service.delivery_diagnostics()['download_issues'] == []


def test_time_ahead_command_keeps_downlink_order_without_failing_poll(tmp_path):
    wire, now = MQWire(), [NOW]
    ahead = wire.transport(B, tmp_path / 'ahead.db', role='service', clock=lambda: now[0] + 3600)
    service = wire.transport(B, tmp_path / 'service.db', role='service', clock=lambda: now[0])
    collector = wire.transport(B, tmp_path / 'collector.db', role='collector', clock=lambda: now[0])
    ahead.send(cmd('cmd-ahead', NOW + 7200))
    service.send(cmd('cmd-later'))
    assert collector.poll(control_intake=True) == []
    assert list(downloads(collector).values()) == [('STORED', 'ENVELOPE_TIME_AHEAD'), ('STORED', '')]
    now[0] += 3600
    assert [row['envelope']['message_id'] for row in collector.poll(control_intake=True)] == ['cmd-ahead', 'cmd-later']


def test_command_expired_at_download_settles_into_failed_receipt(tmp_path):
    wire, now = MQWire(), [NOW]
    service = wire.transport(B, tmp_path / 'service.db', role='service', clock=lambda: now[0])
    collector = wire.transport(B, tmp_path / 'collector.db', role='collector', clock=lambda: now[0])
    command = cmd(expires_at=NOW + 10)
    assert service.send(command)['status'] == 'accepted'
    now[0] += 60
    rows = collector.poll(control_intake=True)
    assert [row['kind'] for row in rows] == ['command']
    assert list(downloads(collector).values()) == [('STAGED', '')]
    outcome = ReceiverLedger(tmp_path / 'ledger.db', B, clock=lambda: now[0]).execute(
        rows[0]['envelope']['payload'], lambda *_: pytest.fail('expired command executed'))
    assert (outcome['status'], outcome['evidence']) == ('failed', 'command-expired-before-execution')
    collector.publish_receipt(command, outcome)
    collector.ack(rows[0]['source_token'])
    assert service.reconcile(command)['status'] == 'failed'


def test_expired_and_poison_staged_rows_are_isolated_and_later_rows_continue(tmp_path):
    wire, now = MQWire(), [NOW]
    short = wire.transport(B, tmp_path / 'short.db', role='collector', clock=lambda: now[0], envelope_ttl=10)
    collector = wire.transport(B, tmp_path / 'collector.db', role='collector', clock=lambda: now[0])
    service = wire.transport(B, tmp_path / 'service.db', role='service', clock=lambda: now[0])
    short.publish_event(event('expiring'))
    collector.publish_event(event('poison'))
    assert {row['envelope']['message_id'] for row in service.poll()} == {'expiring', 'poison'}
    with service.store.db() as db:
        data = json.loads(db.execute("SELECT data FROM tx_message WHERE id='poison'").fetchone()[0])
        data['payload_hash'] = 'f' * 64
        db.execute("UPDATE tx_message SET data=? WHERE id='poison'", (json.dumps(data),))
    now[0] += 60
    collector.publish_event(event('healthy'))
    assert [row['envelope']['message_id'] for row in service.poll()] == ['healthy']
    assert source(service, 'expiring') == {'acked': 1, 'reason': 'ENVELOPE_EXPIRED'}
    assert source(service, 'poison') == {'acked': 1, 'reason': 'FILE_QUEUE_ENVELOPE_REJECTED'}
    assert ('QUARANTINED', 'FILE_QUEUE_ENVELOPE_REJECTED') in downloads(service).values()


def test_institution_pending_poison_manifest_does_not_block_following_manifest(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'tests' / 'cutover'))
    from test_institution_path_contract import pair
    _, _, sender, receiver = pair(tmp_path)
    for name in ('poison', 'valid'):
        sender.publish_manifest({'contract': CONTRACT, 'op': 'sync_contacts', 'organization': False}, message_id=name)
    receiver.receive_only(limit=10)
    receiver._stage_downloads()
    with receiver.store.db() as db:
        data = json.loads(db.execute("SELECT data FROM tx_message WHERE id='poison'").fetchone()[0])
        data['payload_hash'] = 'f' * 64
        db.execute("UPDATE tx_message SET data=? WHERE id='poison'", (json.dumps(data),))
    seen = []
    receiver.manifest_handler = lambda data: seen.append(data['message_id'])
    receiver.poll(control_intake=True)
    assert seen == ['valid']
    assert source(receiver, 'poison') == {'acked': 1, 'reason': 'FILE_QUEUE_ENVELOPE_REJECTED'}


# Item 4: only the OSS route exists; a stored mail route is reported, never routed.

def test_manage_cli_rejects_mail_transport(tmp_path):
    completed = subprocess.run([sys.executable, '-B', '-m', 'server.manage', 'bind', '--owner', 'o', '--account', 'a',
                                '--workbench', 'w', '--transport', 'mail'], cwd=ROOT, capture_output=True, text=True,
                               env={**os.environ, 'XUNJIA_DATABASE_URL': 'sqlite:///' + str(tmp_path / 'b.sqlite')},
                               timeout=20)
    assert completed.returncode == 2 and 'invalid choice' in completed.stderr
    assert not (tmp_path / 'b.sqlite').exists()


def test_router_reports_retired_mail_route_without_fallback():
    class Trap:
        binding = B
        def send(self, command):
            pytest.fail('a mail command must never reach an adapter')
    router = TransportRouter({'oss': Trap(), 'mail': Trap(), (B.owner_user_id, B.account_uid, 'mail'): Trap()})
    for operation in (router.send, router.reconcile, router.cancel):
        with pytest.raises(TransportUnavailable, match='TRANSPORT_ROUTE_RETIRED'):
            operation({**cmd(), 'transport': 'mail'})


def test_event_routes_accept_only_oss(tmp_path):
    collector = MQWire().transport(B, tmp_path / 'collector.db', role='collector', clock=lambda: NOW)
    with pytest.raises(ProtocolError):
        collector.queue_event(event('native-1'), routes=('oss', 'mail'))
    assert collector.queue_event(event('native-1'), routes=('oss',)) == 1
    with pytest.raises(ProtocolError):
        collector.queue_replay(1, 1, routes=('mail',))


# Item 5: retention references come from the media index, healed for unindexed rows.

def archive_history(root):
    from server.retained_archive import InstitutionArchive
    archive = InstitutionArchive(root, clock=lambda: NOW)
    digest = 'c' * 64
    archive.accept({'workbench_id': 'wb-a', 'account_uid': 'account-a', 'payload': {'contract': CONTRACT, 'op': 'history', 'items': [{
        'native_id': 'n-1', 'peer_id': 'peer-a', 'direction': 'in', 'occurred_at': NOW - 60, 'text': '', 'type': 'image',
        'session_kind': 'private', 'media': [{'sha256': digest, 'name': 'a.png', 'size': 3, 'state': 'pending'}]}]}})
    return archive, digest


def test_archive_reference_uses_index_and_reindexes_rows_from_unindexed_release(tmp_path):
    from server.retained_archive import InstitutionArchive, _has_reference
    archive, digest = archive_history(tmp_path)
    with archive.db() as db:
        assert _has_reference(db, 'wb-a', 'account-a', digest, NOW - 3600)
        assert not _has_reference(db, 'wb-a', 'account-b', digest, NOW - 3600)
        assert not _has_reference(db, 'wb-a', 'account-a', digest, NOW)
        db.execute('DELETE FROM ip_archive_media')
        assert not _has_reference(db, 'wb-a', 'account-a', digest, NOW - 3600)
    reopened = InstitutionArchive(tmp_path, clock=lambda: NOW)
    with reopened.db() as db:
        assert _has_reference(db, 'wb-a', 'account-a', digest, NOW - 3600)


def test_archive_reference_query_does_not_scan_archive_bodies():
    import inspect
    from server import retained_archive
    assert 'json_each' not in inspect.getsource(retained_archive._has_reference)


# Item 6: subscription-group SQL moved out of production into the test helper.

def test_retired_group_sql_lives_only_in_test_support():
    from server import market_filter_sql
    from tests.market_filter_support import group_predicate, groups_where
    assert not hasattr(market_filter_sql, '_groups_where') and not hasattr(market_filter_sql, '_group_predicate')
    assert groups_where(['bond-all']) == ('1=1', [])
    assert groups_where(['bogus', 'bond-unknown_x']) == ('0', [])
    sql, params = groups_where(['bond-type_中票', 'bond-type_短融', 'bond-tenor_1to3'])
    assert sql.count(' OR ') == 1 and sql.count(' AND ') >= 1 and params[:2] == ['中票', '短融']
    assert group_predicate('bond-clearing_bad') == ('0', [])
    assert market_filter_sql._group_filters(['bogus']) == [('(0)', [])]
    assert market_filter_sql._group_filters(['bond-all']) == []


# Item 7: the offline-bundle fixture no longer leaks its synthetic source root into sys.path.

def test_offline_bundle_test_does_not_leak_sys_path_into_spawned_children():
    completed = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
         'tests/release/test_minimal_offline_bundle.py::test_minimal_bundle_has_no_need_for_x86_or_development_wheelhouse',
         'tests/acceptance/test_fix9_deployment_credentials_20261104.py'],
        cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert completed.returncode == 0, completed.stdout[-3000:]
    assert 'cannot import name' not in completed.stdout
