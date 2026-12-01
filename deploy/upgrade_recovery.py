"""Restore only this upgrade's prior release and verify its business readiness."""
from pathlib import Path
import re
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DeployError, config_fingerprint, effective_env, load_json, read_env
from manager import Manager, TERMINAL


def snapshot_baseline(prefix):
    prefix = Path(prefix)
    # Recovery needs the validated installed release, not an expendable raw
    # bundle. These Manager methods never materialize or install new code.
    bundle = (prefix / 'app').resolve()
    manager = Manager(bundle, prefix)
    with manager.lock():
        manager.ensure_idle()
        manager.service.validate()
        if not manager.service.active():
            raise DeployError('EXISTING_SERVICE_MUST_BE_RUNNING')
        release = manager.current()
        if release is None:raise DeployError('NO_MANAGED_RELEASE')
        health=manager.verify_installed()
        return {'release': str(release), 'build_id': health['build_id'], 'bundle': str(release / 'app'),
                'config': config_fingerprint(prefix / 'config'), 'active': True}


def _owned_transaction(manager, prefix, job_id, previous, records):
    """(current release, this job's single install transaction or None, its records, service touched)."""
    if any(r.get('phase') not in TERMINAL and r.get('upgrade_job') != job_id for r in records):
        raise DeployError('RECOVERY_OTHER_TRANSACTION_ACTIVE')
    own = [r for r in records if r.get('upgrade_job') == job_id]
    installs = [r for r in own if r.get('operation') == 'install']
    if len(installs) > 1:
        raise DeployError('RECOVERY_TRANSACTION_AMBIGUOUS')
    current = manager.current()
    if not installs:
        if own or current != previous:
            raise DeployError('RECOVERY_TRANSACTION_UNPROVEN')
        return current, None, own, False
    txn = installs[0]
    target = Path(txn.get('target', ''))
    if txn.get('previous') != str(previous) or target.parent != prefix / 'releases' or target.name != txn['id']:
        raise DeployError('RECOVERY_TRANSACTION_MISMATCH')
    if current not in (previous, target):
        raise DeployError('RECOVERY_CURRENT_CHANGED')
    for record in own:
        if record is txn:continue
        if record.get('operation') != 'rollback' or record.get('previous') != str(target) or record.get('target') != str(previous):
            raise DeployError('RECOVERY_TRANSACTION_MISMATCH')
    return current, txn, own, bool(txn.get('service_touched') or txn.get('switched'))


def _restoration_completed(manager, prefix, job_id, baseline, previous, old, own):
    """True when an owned restoration already finished and the exact recorded boot still serves."""
    # Reconcile without granting any new stop/switch/write authority. Old code may
    # have refreshed credentials after restart, so require the exact recorded boot.
    for record in own:
        receipt=record.get('restoration')
        expected_phase=('ABORTED','RECOVERED') if record.get('operation')=='install' else ('COMMITTED',)
        if (record.get('phase') not in expected_phase or not isinstance(receipt,dict)
                or receipt.get('job_id')!=job_id or receipt.get('transaction')!=record['id']
                or receipt.get('release')!=str(previous)
                or receipt.get('config_before_start')!=baseline['config']):continue
        saved=receipt.get('health')
        if (not isinstance(saved,dict) or not saved.get('boot_id')
                or saved.get('build_id')!=baseline['build_id']
                or saved.get('release_id')!=old.get('release_id')):continue
        manager.ensure_idle()
        cfg=effective_env(read_env(prefix/'config/xunjia.env'),prefix,previous/'app')
        health=manager.check_health(previous,cfg)
        if any(health.get(key)!=saved.get(key) for key in ('build_id','release_id','boot_id','pid')):
            raise DeployError('RECOVERY_RESTORED_PROCESS_CHANGED')
        return True
    return False


def recover_job(prefix, job_id, baseline, *, on_admitted=None):
    prefix = Path(prefix)
    if not re.fullmatch('[0-9a-f]{32}', job_id):
        raise DeployError('INVALID_UPGRADE_JOB')
    previous = Path(baseline['release'])
    if previous.resolve() != previous or previous.parent != prefix / 'releases':
        raise DeployError('RECOVERY_BASELINE_INVALID')
    manager = Manager(Path(baseline['bundle']), prefix)
    with manager.lock():
        manager.service.validate()
        old = manager.validate_release(previous)
        if old.get('build_id') != baseline['build_id'] or not baseline.get('active'):
            raise DeployError('RECOVERY_BASELINE_INVALID')
        records = [load_json(p) for p in (prefix / 'deployments').glob('*.json')]
        current, txn, own, touched = _owned_transaction(manager, prefix, job_id, previous, records)
        if (current==previous and own and all(r.get('phase') in TERMINAL for r in own) and manager.service.active()
                and _restoration_completed(manager, prefix, job_id, baseline, previous, old, own)):
            if on_admitted is not None:
                on_admitted()
            # Keep the established result schema: an older worker forwards
            # these fields directly into its strict UpgradeStore.detail().
            return {'rollback':'restored','health':'ready','previous_build':baseline['build_id']}
        # All new recovery actions still require the complete configuration guard.
        if config_fingerprint(prefix / 'config') != baseline['config']:
            raise DeployError('RECOVERY_CONFIG_CHANGED')
        # Manual requests are claimed only after this same admission check,
        # under the deployment lock, before any recovery action can run.
        if txn is not None and txn.get('business_user_transition'):
            raise DeployError('LEGACY_ROOT_RESTART_FORBIDDEN')
        if on_admitted is not None:
            on_admitted()
        if txn is not None and (current != previous or any(r.get('phase') not in TERMINAL for r in own)):
            manager.restore(txn)
            for record in own:
                if record is not txn and record.get('phase') not in TERMINAL:
                    manager.phase(record, 'RECOVERED')
        if manager.current() != previous:
            raise DeployError('RECOVERY_WRONG_RELEASE')
        if not manager.service.active():
            manager.service.stop()
            manager.recover_quote_credentials()
            manager.service.start()
        health = manager.verify_installed()
        if health.get('build_id') != baseline['build_id']:
            raise DeployError('RECOVERY_WRONG_RELEASE')
        return {'rollback': 'restored' if touched else 'not_needed', 'health': 'ready',
                'previous_build': baseline['build_id']}
