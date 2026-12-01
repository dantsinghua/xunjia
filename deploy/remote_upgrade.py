"""Independent systemd upgrade worker; survives xunjia-agent restart."""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from contextvars import ContextVar

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
from server.upgrade_control import (UpgradeStore, load_channel, private_directory, RecoveryBusyError,
                                    installer_unconfirmed, INSTALLER_STOP_CODES, check_release_sequence)
from server.upgrade_retention import register_artifact
from server.upgrade_diagnostics import event, try_terminal_notice, record_exception
from server.upgrade_schedule import automatic_job_allowed
from relay.file_gateway import FileGatewayError
from server.upgrade_config_io import institution_config_path
from deploy.common import fsync_dir
from deploy.upgrade_recovery import snapshot_baseline, recover_job
from deploy.upgrade_supervisor import run_install, stop_installer, InstallerNotStopped, apply_budget

LOCAL_SIGNED_INPUT_VERSION = 1

CURRENT_JOB = ContextVar('upgrade_job', default=None)


def recover_interrupted(store, prefix, job, stage, *, recovery_owner=None):
    """A restarted worker restores its saved baseline, never replays a download."""
    identity = job['id']
    if job['state']=='installing' and _reconcile_verified_install(store,prefix,job,stage):
        return
    if (job['state'] == 'installing' or job['state'] == 'unknown' and job['code'] == 'UPGRADE_ROLLBACK_FAILED'
            or installer_unconfirmed(job)):
        recovery = store.get('recovery:' + identity, {})
        claimed = False

        def claim():
            nonlocal claimed, recovery
            if recovery_owner is not None:
                # Called with both operation and deployment locks held, after
                # baseline/current/config admission, immediately before actions.
                config = load_channel(prefix)
                if '*' not in config['operators'] and recovery_owner not in config['operators']:
                    raise ValueError('UPGRADE_RECOVERY_PERMISSION_REVOKED')
                current = store.recovery_target(identity)
                if not current or current['state'] not in ('unknown','installing'):
                    raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
                from deploy.upgrade_supervisor import unit_status, validate_unit, unit_quiescent
                if recovery.get('original_code') in INSTALLER_STOP_CODES:
                    stop_installer('xunjia-upgrade-apply-' + identity + '.service', prefix)
                for unit in ('xunjia-upgrade-' + identity + '.service',
                             'xunjia-upgrade-apply-' + identity + '.service'):
                    status = unit_status(unit)
                    validate_unit(unit, status, prefix)
                    if not unit_quiescent(unit, status):
                        raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
            with store.db() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT value FROM setting WHERE key=?', ('recovery:' + identity,)).fetchone()
                recovery = json.loads(row[0]) if row else {}
                if recovery_owner is not None:
                    request = recovery.get('manual_request', {})
                    if request.get('state') != 'pending' or request.get('owner') != recovery_owner:
                        raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
                    request.update(state='running')
                recovery.update(attempts=recovery.get('attempts', 0) + 1, state='running')
                db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                           ('recovery:' + identity, json.dumps(recovery)))
                db.execute("UPDATE job SET state='unknown',code='UPGRADE_ROLLBACK_FAILED',updated_at=? WHERE id=?",
                           (time.time(), identity))
            claimed = True
            store.detail(identity, phase='rolling_back', rollback='running')
            event(store, identity, 'recovery', 'UPGRADE_WORKER_INTERRUPTED')
            stop_installer('xunjia-upgrade-apply-' + identity + '.service', prefix)

        try:
            if recovery_owner is None:
                claim()
            path = stage / 'baseline.json'
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError('RECOVERY_BASELINE_UNAVAILABLE')
            baseline = json.loads(path.read_text())
            if recovery_owner is None:
                restored = recover_job(prefix, identity, baseline)
            else:
                restored = recover_job(prefix, identity, baseline, on_admitted=claim)
            code = 'UPGRADE_ROLLBACK_SUCCEEDED' if restored['rollback'] == 'restored' else 'UPGRADE_FAILED_OLD_VERSION_HEALTHY'
            recovery.update(state='complete', code=code)
        except Exception as exc:
            raw_code = getattr(exc, 'code', str(exc))
            reason = raw_code if isinstance(raw_code, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,100}', raw_code) else 'RECOVERY_CHECK_FAILED'
            if recovery_owner is not None and not claimed:
                store.reject_recovery(identity, reason)
                return
            recovery.setdefault('original_code', reason)
            recovery.update(state='pending', code=reason)
            if recovery_owner is not None:
                recovery['manual_request'].update(state='complete', code=reason)
            store.recovery_result(identity, recovery, state='unknown', code='UPGRADE_ROLLBACK_FAILED',
                detail={'phase': 'failed', 'rollback': 'failed', 'health': 'unverified'})
            event(store, identity, 'unknown', 'UPGRADE_ROLLBACK_FAILED')
            event(store, identity, 'recovery', reason)
        else:
            if recovery_owner is not None:
                recovery['manual_request'].update(state='complete', code=code)
            # No event failure may turn an already committed restoration back
            # into UNKNOWN or leave a running authorization behind.
            store.recovery_result(identity, recovery, state='failed', code=code,
                detail={'phase': 'failed', **restored, 'code': 'UPGRADE_WORKER_INTERRUPTED'}, notify=True)
    else:
        state = 'unknown' if job['state'] == 'downloading' else 'failed'
        # Outcome and last physical phase are separate: an interrupted download may have consumed a file.
        _terminal(store,identity,state,'UPGRADE_INTERRUPTED_BEFORE_SWITCH',
                  {'phase':job['state'],'rollback':'not_needed','health':'unverified'},'UPGRADE_INTERRUPTED_BEFORE_SWITCH')



def atomic_bytes(path, blob):
    temporary = path.with_suffix(path.suffix + '.partial')
    fd=os.open(temporary, os.O_WRONLY|os.O_EXCL|os.O_CREAT|os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd,'wb') as stream:
        stream.write(blob)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fsync_dir(path.parent)


def _terminal(store, identity, state, code, result, event_code, *, base_bundle=None, details=None, sequence=None):
    from server.upgrade_control import set_setting
    stamp=time.time()
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE job SET state=?,code=?,result=?,updated_at=? WHERE id=?',
                   (state,code,json.dumps(result),stamp,identity))
        if base_bundle is not None:
            set_setting(db,'base_bundle',base_bundle)
        if sequence is not None:
            row=db.execute("SELECT value FROM setting WHERE key='release_sequence'").fetchone()
            set_setting(db,'release_sequence',max(sequence,json.loads(row[0]) if row else 0))
        set_setting(db,'terminal_notice:'+identity,
                    {'at':stamp,'phase':state,'code':event_code,'details':details or {}})
    try_terminal_notice(store,identity)


def _finish_empty(store, job_id, pending):
    _terminal(store,job_id,'empty','',{'phase':'empty','pending_observed':pending,
              'rollback':'not_needed','health':'unverified'},'UPGRADE_QUEUE_EMPTY')


def _finish_install(store,job,receipt):
    result={**receipt['result'],'phase':'succeeded','rollback':'not_needed','health':'ready',
            'previous_build':receipt['previous_build']}
    _terminal(store,job['id'],'succeeded','',result,'UPGRADE_SUCCEEDED',base_bundle=receipt['bundle'],
              details={'target_build':receipt['result']['build_id'],'health':'ready'},
              sequence=receipt.get('release_sequence'))


def _reconcile_verified_install(store,prefix,job,stage):
    """Recheck a durable installer receipt on restart without consuming or applying a package."""
    from server.upgrade_config_io import read_private_json
    marker=stage/'verified-install.json'
    if not marker.exists() and not marker.is_symlink():
        return False
    try:
        from server.upgrade_control import read_signed_local_package
        receipt=read_private_json(marker,limit=3*1024*1024,flags=os.O_NONBLOCK,
                                  unsafe=ValueError('UPGRADE_COMPLETION_RECEIPT_INVALID'))
        baseline=read_private_json(stage/'baseline.json',limit=2*1024*1024,flags=os.O_NONBLOCK,
                                   unsafe=ValueError('UPGRADE_BASELINE_INVALID'))
        if (receipt['job_id']!=job['id'] or receipt['package_sha256']!=job['package_sha256']
                or hashlib.sha256(read_signed_local_package(stage/'package.zip',private=True)).hexdigest()!=job['package_sha256']
                or receipt['previous_build']!=baseline['build_id']
                or not Path(receipt['bundle']).is_absolute()
                or receipt['result']['status']!='UPGRADE_APPLIED_LOCAL_CHECKS_PASSED'
                or receipt['result']['build_id']!=job['target_build']
                or snapshot_baseline(prefix)['build_id']!=job['target_build']):
            raise ValueError('UPGRADE_COMPLETION_RECEIPT_MISMATCH')
        _finish_install(store,job,receipt)
    except Exception:
        store.update(job['id'],'unknown',code='UPGRADE_FINALIZATION_UNCONFIRMED')
        logging.getLogger(__name__).warning('Upgrade completion needs reconciliation for job %s',job['id'])
    return True


def _defer_pending(store, job, config, error):
    """Only a failed read-only count, before download intent, may be retried."""
    from server.upgrade_control import set_setting
    transient=(error.code in ('FILE_GATEWAY_UNAVAILABLE','FILE_RATE_LIMITED') or
               error.code=='FILE_GATEWAY_HTTP_ERROR' and (error.status==408 or 500 <= (error.status or 0) < 600))
    identity=job['id']
    if not transient or store.get('automatic:'+identity) is None or not automatic_job_allowed(store,identity,config,job['owner']):
        return False
    previous=store.get('query_retry:'+identity,{})
    attempts=previous.get('attempts',0)+1
    if attempts>=4:
        return False
    now=time.time()
    with store.db() as db:
        set_setting(db,'query_retry:'+identity,{'attempts':attempts,'next_at':now+15*(2**(attempts-1)),
                                                'last_code':error.code})
        db.execute("UPDATE job SET state='queued',code='UPGRADE_PENDING_RETRY',updated_at=? WHERE id=?",(now,identity))
    event(store,identity,'queued','UPGRADE_PENDING_RETRY')
    return True


def apply_capsule(stage, base, prefix, *, apply):
    output = stage / ('apply.log' if apply else 'check.log')
    env = dict(os.environ)
    env.pop('XUNJIA_UPGRADE_BASE_HINT', None)
    if base is not None and Path(base).is_absolute():
        env['XUNJIA_UPGRADE_BASE_HINT'] = str(base)
    # The installer already verifies baseline bytes, takes release locks,
    # preserves configuration and rolls back on failed service health checks.
    if apply and CURRENT_JOB.get():
        job_id = CURRENT_JOB.get()
        store = UpgradeStore(Path(prefix) / 'state/upgrade')
        seen = set()
        failures = set()
        def progress():
            names = {'PREPARING':'preparing','STAGED':'prepared','STOPPING':'switching',
                     'MIGRATING':'switching','LAYOUT_READY':'switching','SWITCHING':'switching',
                     'STARTING':'health_check','COMMITTED':'checking','ABORTED':'rollback_check',
                     'RECOVERY_REQUIRED':'rolling_back'}
            try:
                for path in sorted((Path(prefix) / 'deployments').glob('*.json'))[-128:]:
                    if path.is_symlink() or path.stat().st_size > 65536:continue
                    record = json.loads(path.read_text())
                    key = (record.get('id'),record.get('phase'))
                    if record.get('upgrade_job') != job_id or key in seen or record.get('phase') not in names:continue
                    seen.add(key)
                    phase = names[record['phase']]
                    store.detail(job_id, phase=phase)
                    event(store, job_id, phase, 'DEPLOY_' + record['phase'])
            except Exception as exc:
                # Diagnostics never control the installer; report each failure kind once.
                if type(exc) not in failures:
                    failures.add(type(exc))
                    record_exception(store, job_id, 'installing', 'UPGRADE_PROGRESS_REPORT_FAILED', exc)
        returncode = run_install(prefix, CURRENT_JOB.get(), sys.executable,
                                 APP / 'deploy/upgrade_subprocess.py', timeout=apply_budget(stage / 'upgrade.py'),
                                 progress=progress)
    else:
        with output.open('xb') as log:
            process = subprocess.run([sys.executable, '-I', '-B', str(stage / 'upgrade.py'),
                                  '--prefix', str(prefix),
                                  '--apply' if apply else '--check'],
                                 stdout=log, stderr=subprocess.STDOUT, timeout=3600, env=env)
            log.flush()
            os.fsync(log.fileno())
        returncode = process.returncode
    if returncode == 124:
        raise ValueError('INSTALLER_TIMEOUT')
    if returncode and not output.is_file():
        raise ValueError('INSTALLER_FAILED_NO_OUTPUT')
    if returncode:
        with output.open('rb') as log:
            log.seek(max(0, output.stat().st_size - 4096))
            lines = log.read().decode('utf8', errors='replace').strip().splitlines()
        code = lines[-1] if lines else ''
        if re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', code):
            raise ValueError(code)
        raise ValueError('UPGRADE_APPLY_FAILED_SEE_LOCAL_LOG' if apply else 'UPGRADE_PREFLIGHT_FAILED_SEE_LOCAL_LOG')
    if output.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('UPGRADE_RESULT_INVALID')
    try:
        result = json.loads(output.read_text().strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ValueError('UPGRADE_RESULT_INVALID') from None
    expected = 'UPGRADE_APPLIED_LOCAL_CHECKS_PASSED' if apply else 'CHECK_PASSED_NO_SERVICE_CHANGES'
    if result.get('status') != expected:
        raise ValueError('UPGRADE_RESULT_INVALID')
    return result


def _local_package(store, job, stage):
    local_input=store.get('input:'+job['id'])
    if local_input is None:
        if job['package_sha256']:
            raise ValueError('UPGRADE_LOCAL_INPUT_MISSING')
        return None
    if (not isinstance(local_input,dict) or set(local_input)!={'kind','sha256'}
            or local_input.get('kind')!='signed_local'
            or local_input.get('sha256')!=job['package_sha256']):
        raise ValueError('UPGRADE_LOCAL_INPUT_INVALID')
    from server.upgrade_control import read_signed_local_package
    package_bytes=read_signed_local_package(stage/'package.zip',private=True)
    if hashlib.sha256(package_bytes).hexdigest()!=local_input['sha256']:
        raise ValueError('UPGRADE_LOCAL_PACKAGE_CHANGED')
    return package_bytes


def _download_package(store, prefix, job, config, stage, track):
    """The single pending channel package, or None when the job already finished/deferred."""
    job_id = job['id']
    # Import the literal env parser under a unique name: the installer
    # subprocess loads its own verified deployment modules later.
    spec = importlib.util.spec_from_file_location('upgrade_env', APP / 'deploy/common.py')
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    env = common.effective_env(common.read_env(prefix / 'config/xunjia.env'), prefix, APP)
    connection_path = institution_config_path(env.get('XUNJIA_INSTITUTION_CONFIG',''), env.get('XUNJIA_STATE_DIR',''))
    from relay.file_gateway_connection import protected_auth_path, resolve_tls_files, connection_client
    from relay.file_gateway import GatewayAuth
    if connection_path.stat().st_mode & 0o077:
        raise ValueError('INSTITUTION_CONFIG_NOT_PRIVATE')
    connection = resolve_tls_files(json.loads(connection_path.read_text()), connection_path.parent)
    auth = GatewayAuth.from_file(protected_auth_path(connection_path, connection['auth_file']))
    from relay.site_egress import client_gateway
    with client_gateway(env.get('XUNJIA_EGRESS_GATEWAY','')):
        client = connection_client(connection, auth, path=config['queue'])
    client.timeout = 60
    try:
        pending = client.pending()
    except FileGatewayError as exc:
        if _defer_pending(store,job,config,exc):
            return None
        raise
    if type(pending) is not int or pending < 0:
        raise ValueError('UPGRADE_PENDING_INVALID')
    automatic=store.get('automatic:'+job_id)
    if automatic:
        store.set('last_auto_queue_check', {'job_id':job_id,'day':automatic['day'],
                                            'checked_at':time.time(),'pending':pending})
    if pending > 1:
        raise ValueError('UPGRADE_MULTIPLE_PENDING_PACKAGES')
    if pending == 0:
        _finish_empty(store,job_id,0)
        return None
    if not automatic_job_allowed(store,job_id,load_channel(prefix),job['owner']):
        raise ValueError('UPGRADE_SCHEDULE_EXPIRED')
    track['phase'] = 'downloading'
    store.update(job_id, 'downloading', code='')
    store.detail(job_id, phase='downloading')
    event(store, job_id, 'downloading', 'UPGRADE_DOWNLOAD_STARTED')
    file = client.download()  # Consuming operation: NO implicit retry.
    if file is None:
        _finish_empty(store,job_id,1)
        return None
    atomic_bytes(stage / 'package.zip', file.content)
    return file.content


def _verify_and_install(store, prefix, job_id, config, stage, package_bytes, track):
    installed = lambda: json.loads((prefix / 'app/VERSION.json').read_text())['build_id']
    package_sha256 = hashlib.sha256(package_bytes).hexdigest()
    track['phase'] = 'verifying'
    store.update(job_id, 'verifying', package_sha256=package_sha256)
    store.detail(job_id, phase='verifying')
    event(store, job_id, 'verifying', 'UPGRADE_PACKAGE_STORED', package_sha256=package_sha256)
    from relay.upgrade_package import verify_package
    manifest, source = verify_package(package_bytes, config['public_key'].encode('ascii'),
                                      config['site_id'], installed())
    target_build = manifest['target_build']
    store.update(job_id, 'verifying', target_build=target_build)
    event(store, job_id, 'verifying', 'UPGRADE_SIGNATURE_VERIFIED', target_build=target_build)
    if installed() == target_build:
        # Duplicate delivery is harmless, but is not a new install.
        _terminal(store,job_id,'succeeded','ALREADY_INSTALLED',
                  {'phase':'succeeded','rollback':'not_needed','health':'unverified'},'ALREADY_INSTALLED')
        return
    sequence = check_release_sequence(store, source)
    atomic_bytes(stage / 'upgrade.py', source)
    try:
        hint = store.get('base_bundle', config.get('base_bundle', ''))
    except (OSError, ValueError):
        hint = None
    base = Path(hint) if isinstance(hint, str) and hint and Path(hint).is_absolute() else None
    checked = apply_capsule(stage, base, prefix, apply=False)
    if checked.get('build_id') != target_build:
        raise ValueError('UPGRADE_TARGET_MISMATCH')
    target_bundle = Path(checked['bundle'])
    register_artifact(store, target_bundle, 'bundle')
    baseline = snapshot_baseline(prefix)
    track['baseline'] = baseline
    atomic_bytes(stage / 'baseline.json', json.dumps(baseline).encode())
    store.detail(job_id, phase='preflight', previous_build=baseline['build_id'], health='ready')
    event(store, job_id, 'preflight', 'UPGRADE_PREFLIGHT_PASSED', previous_build=baseline['build_id'])
    track['phase'] = 'installing'
    store.update(job_id, 'installing')
    store.detail(job_id, phase='installing', health='unverified')
    event(store, job_id, 'installing', 'UPGRADE_INSTALL_STARTED')
    token = CURRENT_JOB.set(job_id)
    try:
        result = apply_capsule(stage, base, prefix, apply=True)
    finally:
        CURRENT_JOB.reset(token)
    if result.get('build_id') != target_build or installed() != target_build:
        raise ValueError('UPGRADE_TARGET_MISMATCH')
    track['phase']='finalizing'
    receipt={'job_id':job_id,'package_sha256':package_sha256,
             'previous_build':baseline['build_id'],'bundle':str(target_bundle),'result':result,
             'release_sequence':sequence}
    atomic_bytes(stage/'verified-install.json',json.dumps(receipt).encode())
    return receipt


def _record_failure(store, prefix, job_id, exc, track):
    phase, baseline = track['phase'], track['baseline']
    # An ambiguous consumed download or an interrupted installer needs
    # reconciliation, never another automatic download/apply attempt.
    state = 'unknown' if phase in ('downloading', 'installing') else 'failed'
    code = getattr(exc,'code',str(exc))
    if not isinstance(code,str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', code):
        code = 'UPGRADE_' + type(exc).__name__.upper()
    event(store, job_id, phase, code)
    store.detail(job_id, phase=phase, code=code)
    if phase == 'installing' and baseline is not None and not isinstance(exc, InstallerNotStopped):
        store.detail(job_id, phase='rolling_back', rollback='running')
        event(store, job_id, 'rolling_back', 'UPGRADE_RECOVERY_STARTED', previous_build=baseline['build_id'])
        try:
            restored = recover_job(prefix, job_id, baseline)
        except Exception as recovery_error:
            raw_reason = getattr(recovery_error, 'code', '')
            reason = raw_reason if isinstance(raw_reason, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,100}', raw_reason) else 'RECOVERY_CHECK_FAILED'
            store.recovery_result(job_id, {'attempts':1,'state':'pending','original_code':reason,'code':reason},
                state='unknown',code='UPGRADE_ROLLBACK_FAILED',
                detail={'phase':'failed','rollback':'failed','health':'unverified'},notify=True)
            event(store, job_id, 'recovery', reason)
        else:
            outcome_code = 'UPGRADE_ROLLBACK_SUCCEEDED' if restored['rollback']=='restored' else 'UPGRADE_FAILED_OLD_VERSION_HEALTHY'
            store.recovery_result(job_id, {'attempts':1,'state':'complete','code':outcome_code},
                state='failed',code=outcome_code,detail={'phase':'failed',**restored,'code':code},notify=True)
        return
    if isinstance(exc, InstallerNotStopped):
        store.detail(job_id, rollback='unknown', health='unverified')
    store.update(job_id, state, code=code)


def run(prefix, job_id):
    if not re.fullmatch('[0-9a-f]{32}', job_id):
        raise ValueError('INVALID_JOB')
    prefix = Path(prefix).absolute()
    if prefix.resolve() != prefix or not (prefix / 'config/xunjia.env').is_file():
        raise ValueError('INVALID_PREFIX')
    store = UpgradeStore(prefix / 'state/upgrade')
    # Diagnostic return is owned by the control daemon's scan_logs outbox pass.
    with ExitStack() as cleanup:
        cleanup.enter_context(store.lock(blocking=True))
        job = store.latest()
        if job and job['id'] == job_id and job['state'] in ('downloading', 'verifying', 'installing'):
            recover_interrupted(store, prefix, job, private_directory(store.root / 'jobs' / job_id))
            return
        if not job or job['id'] != job_id or not (job['state'] == 'queued' or
                job['state'] == 'unknown' and job['code'] == 'UPGRADE_START_NOT_CONFIRMED'):
            return
        if store.get('query_retry:'+job_id,{}).get('next_at',0) > time.time():
            return
        stage = private_directory(store.root / 'jobs' / job_id)
        track = {'phase': 'queued', 'baseline': None}
        store.detail(job_id, phase='queued', rollback='not_needed', health='unverified')
        try:
            config = load_channel(prefix)
            if '*' not in config['operators'] and job['owner'] not in config['operators']:
                raise ValueError('UPGRADE_OPERATOR_REVOKED')
            if not automatic_job_allowed(store,job_id,config,job['owner']):
                raise ValueError('UPGRADE_SCHEDULE_EXPIRED')
            package_bytes = _local_package(store, job, stage)
            if package_bytes is None:
                package_bytes = _download_package(store, prefix, job, config, stage, track)
                if package_bytes is None:
                    return
            receipt = _verify_and_install(store, prefix, job_id, config, stage, package_bytes, track)
            if receipt is not None:
                _finish_install(store,job,receipt)
        except Exception as exc:
            if track['phase']=='finalizing':
                # Installation and the target identity were already verified. Never roll back for
                # a subsequent ledger failure. A saved receipt allows non-mutating reconciliation.
                if not (stage/'verified-install.json').is_file():
                    store.update(job_id,'unknown',code='UPGRADE_FINALIZATION_UNCONFIRMED')
                raise
            _record_failure(store, prefix, job_id, exc, track)
        finally:
            register_artifact(store, stage, 'job')

if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--job', required=True)
    args = parser.parse_args()
    run(args.prefix, args.job)
