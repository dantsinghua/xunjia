"""Offline regressions for upgrade admission order and the frozen mount helper."""
from pathlib import Path
import shutil

import pytest

from deploy import control_contract
from server.upgrade_control import UpgradeControl


def insert_job(store, stamp, state, identity):
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (identity, state, 'operator', stamp, stamp))


@pytest.mark.parametrize('second_stamp', [99, 100])
def test_clock_does_not_choose_or_recover_across_newer_job(tmp_path, second_stamp):
    control = UpgradeControl(prefix=tmp_path)
    store = control.store()
    first, second = 'e' * 32, 'a' * 32
    insert_job(store, 100, 'unknown', first)
    insert_job(store, second_stamp, 'installing', second)
    assert store.latest()['id'] == second
    blockers = [{'job_id': second}, {'job_id': first}, {'kind': 'ledger'}]
    assert control._selected_job(store, blockers)['id'] == second
    assert store.recovery_target(second)['id'] == second
    with pytest.raises(ValueError, match='UPGRADE_RECOVERY_JOB_CHANGED'):
        store.recovery_target(first)
    store.set('manual_recovery_job', first)
    assert control._selected_job(store, blockers)['id'] == first
    store.update(second, 'succeeded')
    assert store.recovery_target(first)['id'] == first


def synthetic_bundle(tmp_path):
    bundle = tmp_path / 'bundle'
    deploy = bundle / 'deploy'
    deploy.mkdir(parents=True)
    for name in control_contract.FROZEN.values():
        (deploy / name).write_text(name)
    (bundle / 'requirements.lock').write_text('')
    return bundle


@pytest.mark.parametrize('existing', [True, False])
@pytest.mark.parametrize('layout', ['changed', 'link', 'no_file', 'bad_pin'])
def test_mount_identity_required_at_install(tmp_path, existing, layout):
    bundle = synthetic_bundle(tmp_path)
    prefix = tmp_path / 'prefix'
    if existing:
        (prefix / 'control/bootstrap_lib').mkdir(parents=True)
        for dest, src in control_contract.FROZEN.items():
            shutil.copyfile(bundle / 'deploy' / src, prefix / 'control' / dest)
    mount = bundle / 'deploy/mount_xunjia.py'
    if layout == 'link':
        target = tmp_path / 'original'
        shutil.copyfile(Path(control_contract.__file__).with_name('mount_bootstrap.py'), target)
        mount.unlink()
        mount.symlink_to(target)
    elif layout == 'no_file':
        mount.unlink()
    elif layout == 'bad_pin':
        (bundle / 'deploy/mount_bootstrap.py').write_text('altered')
    with pytest.raises(ValueError, match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        control_contract.check_installed(bundle, prefix)
    assert prefix.exists() == existing


@pytest.mark.parametrize('name', ['mount_xunjia.py', 'mount_bootstrap.py'])
def test_frozen_mount_is_accepted_only_in_its_current_bundle_location(tmp_path, name):
    bundle = synthetic_bundle(tmp_path)
    shutil.copyfile(Path(control_contract.__file__).with_name('mount_bootstrap.py'), bundle / 'deploy' / name)
    if name!='mount_bootstrap.py':
        with pytest.raises(ValueError, match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
            control_contract.check_installed(bundle,tmp_path/'site')
        return
    assert control_contract.check_installed(bundle, tmp_path / 'prefix')['compatible']


def test_worker_handles_newest_named_job_after_clock_correction(tmp_path, monkeypatch):
    from deploy import remote_upgrade as worker
    control = UpgradeControl(prefix=tmp_path)
    store = control.store()
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/xunjia.env').touch(mode=0o600)
    earlier, latest = '1' * 32, '2' * 32
    insert_job(store, 200, 'succeeded', earlier)
    insert_job(store, 100, 'queued', latest)
    monkeypatch.setattr(worker, 'load_channel', lambda prefix: {'operators': []})
    worker.run(tmp_path, latest)
    assert store.job(latest)['code'] == 'UPGRADE_OPERATOR_REVOKED'
    assert store.job(earlier)['state'] == 'succeeded'
