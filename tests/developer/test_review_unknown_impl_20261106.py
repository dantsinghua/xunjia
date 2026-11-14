"""Unknown upgrades are reconciled from exact local evidence, never re-downloaded."""
import json

import pytest

from server.upgrade_control import UpgradeControl, UpgradeStore
from server.quote_deployment import deployment_guard, QuoteDeploymentBusy


OLD, NEW = 'a' * 32, 'b' * 32


@pytest.fixture
def site(tmp_path, monkeypatch):
    from deploy import upgrade_supervisor
    prefix = tmp_path / 'site'
    store = UpgradeStore(prefix / 'state/upgrade')
    control = UpgradeControl(prefix)
    monkeypatch.setattr(control, 'configured', lambda: {'operators': ['operator']})
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                   (OLD, 'unknown', 'operator', 1, 1, 'DOWNLOAD_FAILED'))
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (NEW, 'succeeded', 'operator', 2, 2))
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', lambda unit: {'Id': unit, 'LoadState': 'not-found'})
    monkeypatch.setattr(upgrade_supervisor, 'unit_quiescent', lambda *args: True)
    return prefix, store, control


def row(store, identity=OLD):
    with store.db() as db:
        return dict(db.execute('SELECT * FROM job WHERE id=?', (identity,)).fetchone())


def test_proven_download_only_unknown_closes_without_replaying(site):
    prefix, store, control = site
    store.detail(OLD, phase='downloading', rollback='not_needed', health='unverified')
    control.resume()
    assert row(store)['state'] == 'failed'
    assert row(store)['code'] == 'UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL'
    with deployment_guard(prefix / 'config/innodealing'):
        pass


@pytest.mark.parametrize('side_effect', ['missing-proof', 'installer', 'recovery', 'journal', 'corrupt-journal'])
def test_insufficient_or_conflicting_download_proof_keeps_unknown(site, side_effect):
    prefix, store, control = site
    if side_effect != 'missing-proof':
        store.detail(OLD, phase='downloading', rollback='not_needed', health='unverified')
    if side_effect == 'installer':
        stage = store.root / 'jobs' / OLD
        stage.mkdir(parents=True)
        (stage / 'baseline.json').write_text('{}')
    elif side_effect == 'recovery':
        store.set('recovery:' + OLD, {'state': 'pending'})
    elif 'journal' in side_effect:
        (prefix / 'deployments').mkdir()
        (prefix / 'deployments/operation.json').write_text('invalid' if side_effect == 'corrupt-journal' else
            json.dumps({'phase': 'STOPPING', 'upgrade_job': OLD}))
    control.resume()
    assert row(store)['state'] == 'unknown'
    with pytest.raises(QuoteDeploymentBusy):
        with deployment_guard(prefix / 'config/innodealing'):
            pass


def test_latest_success_does_not_hide_old_unknown_from_operator(site):
    prefix, store, control = site
    result = control.status('operator')
    assert result['job']['id'] == OLD
    assert any(item['job_id'] == OLD for item in result['blockers'])
    with pytest.raises(QuoteDeploymentBusy) as error:
        with deployment_guard(prefix / 'config/innodealing'):
            pass
    assert OLD in str(error.value)


def test_new_upgrade_cannot_bypass_old_unknown(site, monkeypatch):
    prefix, store, control = site
    monkeypatch.setattr('subprocess.run', lambda *args, **kwargs: pytest.fail('No new worker may start'))
    with pytest.raises(ValueError, match='UPGRADE_BLOCKED'):
        control.start('operator')


def test_manual_recovery_can_select_old_blocking_job(site):
    prefix, store, control = site
    store.update(OLD, 'unknown', code='UPGRADE_ROLLBACK_FAILED')
    store.set('recovery:' + OLD, {'state': 'pending', 'attempts': 3})
    result = control.recover('operator', OLD)
    assert store.get('manual_recovery_job') == OLD
    assert result['job']['id'] == OLD
    assert result['job']['recovery']['state'] == 'pending'


def test_pending_recovery_on_failed_old_job_is_visible_and_requestable(site):
    prefix, store, control = site
    store.update(OLD, 'failed', code='UPGRADE_WORKER_INTERRUPTED')
    store.set('recovery:' + OLD, {'state': 'pending', 'attempts': 1})
    assert control.status('operator')['job']['can_recover'] is True
    control.recover('operator', OLD)
    assert store.get('manual_recovery_job') == OLD
    assert row(store)['state'] == 'unknown'


def test_resume_normalizes_old_failed_job_with_unfinished_recovery(site, monkeypatch):
    from deploy import remote_upgrade
    prefix, store, control = site
    store.update(OLD, 'failed', code='UPGRADE_ROLLBACK_FAILED')
    store.set('recovery:' + OLD, {'state': 'pending', 'attempts': 1})
    resumed = []
    monkeypatch.setattr(remote_upgrade, 'recover_interrupted', lambda store, prefix, job, stage: resumed.append(dict(job)))
    control.resume()
    assert len(resumed) == 1 and resumed[0]['id'] == OLD
    assert resumed[0]['state'] == 'unknown'


def test_recovery_cannot_cross_newer_unresolved_job_even_with_newest_success(site):
    prefix, store, control = site
    store.update(OLD, 'unknown', code='UPGRADE_ROLLBACK_FAILED')
    store.set('recovery:' + OLD, {'state': 'pending', 'attempts': 3})
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                   ('c' * 32, 'unknown', 'operator', 1.5, 1.5, 'UPGRADE_ROLLBACK_FAILED'))
    with pytest.raises(ValueError, match='UPGRADE_RECOVERY_JOB_CHANGED'):
        control.recover('operator', OLD)
    assert store.get('recovery:' + OLD)['attempts'] == 3
    assert store.get('manual_recovery_job') is None
