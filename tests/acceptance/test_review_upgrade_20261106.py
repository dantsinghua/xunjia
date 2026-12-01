"""Independent lifecycle contracts; synthetic bundles, no host services or DB."""
import json
from pathlib import Path

import pytest

from deploy import build_incremental as builder
from server.quote_deployment import deployment_guard, QuoteDeploymentBusy
from server.upgrade_control import UpgradeStore
from server.upgrade_automation import schedule
from tests.release.test_incremental_capsule import sample, seal, write
from tests.acceptance.test_remote_upgrade_20261030 import installation, signing


@pytest.mark.parametrize('changed', ['control_bootstrap.py', 'common.py', 'mount_xunjia.py', 'requirements.lock'])
def test_build_rejects_frozen_controller_change_for_every_supported_base(tmp_path, changed):
    roots = [sample(tmp_path / name, label * 64, '# synthetic business\n')
             for name, label in [('base-a', 'a'), ('base-b', 'b'), ('target', 'c')]]
    for root in roots:
        for name in ('install_upgrade_control.py', 'upgrade_daemon.py', 'control_bootstrap.py',
                     'upgrade-recovery.html', 'nginx-xunjia-locations.legacy.conf', 'common.py', 'mount_xunjia.py'):
            write(root, 'deploy/' + name, '# reviewed synthetic immutable content\n')
        write(root, 'requirements.lock', '# reviewed dependency contract\n')
    path = changed if changed == 'requirements.lock' else 'deploy/' + changed
    # Only the second baseline differs: checking the first base is insufficient.
    write(roots[1], path, '# incompatible prior frozen content\n')
    for root, label in zip(roots, ('a', 'b', 'c')):
        seal(root, label * 64)
    output = tmp_path / 'upgrade.py'
    with pytest.raises((ValueError, RuntimeError), match='(?i)(control|bootstrap|requirements|compatib)'):
        builder.build(roots[:2], roots[2], output)
    assert not output.exists(), 'Incompatible capsules must fail before being emitted'


@pytest.mark.parametrize('explicit', [None, False, True])
def test_channel_enable_migrates_only_legacy_missing_schedule_once(installation, tmp_path, monkeypatch, explicit):
    from deploy import enable_remote_upgrade as enable
    case = installation
    if explicit is not None:
        case.store.set('schedule', dict(enabled=explicit, owner='operator'))
    channel = tmp_path / 'channel.json'
    channel.write_text(json.dumps({key: case.config[key]
        for key in ('site_id', 'queue', 'public_key', 'operators')}))
    monkeypatch.setattr(enable, 'current_bundle', lambda prefix, current: Path(case.config['base_bundle']))
    enable.enable(case.prefix, channel)
    # Automatic upgrades are opt-in: a missing choice becomes disabled, explicit choices are kept.
    assert schedule(case.store)['enabled'] is (True if explicit is None else explicit)
    assert case.store.get('schedule')['enabled'] is (True if explicit is None else explicit)
    if explicit is None:
        assert case.store.get('migration:schedule-default-v3')['applied'] is True
    case.store.set('schedule', dict(enabled=False, owner='operator'))
    enable.enable(case.prefix, channel)
    assert schedule(case.store)['enabled'] is False, 'Repeated enable cannot override explicit opt-out'


@pytest.mark.parametrize('old_state,recovery', [('unknown', None), ('failed', 'pending'), ('failed', 'running')])
def test_new_success_cannot_hide_an_older_unknown_or_pending_recovery(tmp_path, old_state, recovery):
    prefix = tmp_path / 'site'
    store = UpgradeStore(prefix / 'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   ('a' * 32, old_state, 'operator', 1, 1))
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   ('b' * 32, 'succeeded', 'operator', 2, 2))
    if recovery:
        store.set('recovery:' + 'a' * 32, dict(state=recovery, attempts=1))
    with pytest.raises(QuoteDeploymentBusy):
        with deployment_guard(prefix / 'config/innodealing'):
            pytest.fail('Latest success is not evidence about the older blocked job')


@pytest.mark.parametrize('executor_alive', [False, True])
def test_download_only_unknown_closes_only_after_both_executors_are_proven_gone(installation, monkeypatch, executor_alive):
    from deploy import upgrade_supervisor
    case = installation
    old, newer = 'a' * 32, 'b' * 32
    with case.store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
            (old, 'unknown', 'operator', 1, 1, 'FILE_GATEWAY_UNAVAILABLE'))
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
            (newer, 'succeeded', 'operator', 2, 2))
    case.store.detail(old, phase='downloading', rollback='not_needed', health='unverified')
    calls = []
    def status(unit):
        calls.append(unit)
        return {'Id': unit, 'LoadState': 'not-found'}
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', status)
    monkeypatch.setattr(upgrade_supervisor, 'unit_quiescent', lambda *args: not executor_alive)
    # Discovery is explicitly offline: unknown cannot be closed by probing a
    # live account, downloading again, or trusting a newer job's success.
    case.ctl.resume()
    with case.store.db() as db:
        previous = dict(db.execute('SELECT * FROM job WHERE id=?', (old,)).fetchone())
    if executor_alive:
        assert previous['state'] == 'unknown'
        with pytest.raises(QuoteDeploymentBusy):
            with deployment_guard(case.prefix / 'config/innodealing'):
                pytest.fail('A live executor still owns the unfinished work')
    else:
        assert previous['state'] == 'failed', 'Proven download-only failure must not block collection forever'
        assert any(old in unit and '-apply-' in unit for unit in calls)
        assert any(old in unit and '-apply-' not in unit for unit in calls)
        with deployment_guard(case.prefix / 'config/innodealing'):
            pass


@pytest.mark.parametrize('failure', [False, True])
def test_fresh_install_requires_control_install_and_health_before_success(tmp_path, monkeypatch, failure):
    from tests.developer.test_fresh_install_impl import fixture, apply
    import install_upgrade_control
    from deploy import install_upgrade_control as packaged
    from common import DeployError
    fresh, manager, _ = fixture(tmp_path, monkeypatch)
    (manager.bundle / 'deploy').mkdir(exist_ok=True)
    (manager.bundle / 'deploy/install_upgrade_control.py').write_text('# synthetic presence marker\n')
    calls = []
    def install(bundle, prefix, **kwargs):
        calls.append((bundle, prefix))
        manager.events.append('control-ready' if not failure else 'control-failed')
        if failure:
            raise DeployError('CONTROL_HEALTH_UNAVAILABLE')
        return {'status': 'CONTROL_READY', 'build_id': 'build'}
    monkeypatch.setattr(install_upgrade_control, 'install', install)
    monkeypatch.setattr(packaged, 'install', install)
    if failure:
        with pytest.raises(DeployError):
            apply(fresh, manager)
        assert not manager.service.active(), 'Failed fresh control setup must not report a completed install'
    else:
        result = apply(fresh, manager)
        assert result['status'] == 'fresh_running_verified'
    assert len(calls) == 1, 'Full installation completion must include the standalone control service'


def test_schedule_migration_failure_keeps_recovery_http_and_login_available(tmp_path, monkeypatch):
    import asyncio
    import threading
    from fastapi.testclient import TestClient
    from deploy import upgrade_daemon
    from server import upgrade_automation
    from tests.acceptance.test_upgrade_recovery_sso_20261102 import make_case, proof
    case = make_case(tmp_path)
    checkpoint = threading.Event()
    ticks = []
    def fail_migration(store):
        raise OSError('synthetic migration disk failure')
    monkeypatch.setattr(upgrade_automation, 'migrate_schedule_defaults', fail_migration)
    monkeypatch.setattr(upgrade_daemon.UpgradeControl, 'resume', lambda self: None)
    monkeypatch.setattr(upgrade_daemon.UpgradeControl, 'maintain', lambda self: None)
    monkeypatch.setattr(upgrade_daemon.UpgradeControl, 'tick', lambda self: ticks.append(True))
    original_sleep = asyncio.sleep
    async def stop_at_cycle(delay, *args, **kwargs):
        if delay == 15:
            checkpoint.set()
            await asyncio.Event().wait()
        else:
            await original_sleep(delay, *args, **kwargs)
    monkeypatch.setattr(upgrade_daemon.asyncio, 'sleep', stop_at_cycle)
    app = upgrade_daemon.create_app(case.prefix)
    with TestClient(app) as client:
        assert checkpoint.wait(3), 'Supervisor must finish one failed migration cycle'
        assert app.state.errors['schedule_migration'] == 'OSError'
        assert ticks == [], 'A failed migration cannot silently run the midnight scheduler'
        assert client.get('/upgrade-recovery').status_code == 200
        response = client.post('/api/auth/sso', json=proof())
        assert response.status_code == 200, response.text
        assert case.auth.verify_token(response.json()['token']).user_id == 'new-owner'
