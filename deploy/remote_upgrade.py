"""Independent systemd upgrade worker; survives xunjia-agent restart."""
from __future__ import annotations
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from contextvars import ContextVar

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
from server.upgrade_control import UpgradeStore, load_channel, private_directory, RecoveryBusyError
from server.upgrade_retention import register_artifact
from server.upgrade_diagnostics import event
from deploy.upgrade_recovery import snapshot_baseline, recover_job
from deploy.upgrade_supervisor import run_install, stop_installer, InstallerNotStopped

LOCAL_SIGNED_INPUT_VERSION = 1

CURRENT_JOB = ContextVar('upgrade_job', default=None)


def recover_interrupted(store, prefix, job, stage, *, recovery_owner=None):
    """A restarted worker restores its saved baseline, never replays a download."""
    identity = job['id']
    if job['state'] == 'installing' or job['state'] == 'unknown' and job['code'] == 'UPGRADE_ROLLBACK_FAILED':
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
                detail={'phase': 'failed', **restored, 'code': 'UPGRADE_WORKER_INTERRUPTED'})
            event(store, identity, 'failed', code, **restored)
    else:
        state = 'unknown' if job['state'] == 'downloading' else 'failed'
        store.update(identity, state, code='UPGRADE_INTERRUPTED_BEFORE_SWITCH')
        store.detail(identity, phase=state, rollback='not_needed', health='unverified')
        event(store, identity, state, 'UPGRADE_INTERRUPTED_BEFORE_SWITCH')


def atomic_bytes(path, blob):
    temporary = path.with_suffix(path.suffix + '.partial')
    with temporary.open('xb') as stream:
        stream.write(blob)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
        def progress():
            names = {'PREPARING':'preparing','STAGED':'prepared','STOPPING':'switching',
                     'MIGRATING':'switching','LAYOUT_READY':'switching','SWITCHING':'switching',
                     'STARTING':'health_check','COMMITTED':'checking','ABORTED':'rollback_check',
                     'RECOVERY_REQUIRED':'rolling_back'}
            for path in sorted((Path(prefix) / 'deployments').glob('*.json'))[-128:]:
                if path.is_symlink() or path.stat().st_size > 65536:continue
                record = json.loads(path.read_text())
                key = (record.get('id'),record.get('phase'))
                if record.get('upgrade_job') != job_id or key in seen or record.get('phase') not in names:continue
                seen.add(key)
                phase = names[record['phase']]
                store.detail(job_id, phase=phase)
                event(store, job_id, phase, 'DEPLOY_' + record['phase'])
        returncode = run_install(prefix, CURRENT_JOB.get(), sys.executable,
                                 APP / 'deploy/upgrade_subprocess.py', progress=progress)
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
        if code in {'NO_INTACT_SUPPORTED_BASE_BUNDLE', 'NO_INTACT_CURRENT_BASE_BUNDLE',
                    'INSTALLED_BUILD_NOT_SUPPORTED', 'INSTALLED_BUILD_UNPROVEN'}:
            raise ValueError(code)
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


def run(prefix, job_id):
    if not re.fullmatch('[0-9a-f]{32}', job_id):
        raise ValueError('INVALID_JOB')
    prefix = Path(prefix).absolute()
    if prefix.resolve() != prefix or not (prefix / 'config/xunjia.env').is_file():
        raise ValueError('INVALID_PREFIX')
    store = UpgradeStore(prefix / 'state/upgrade')
    with store.lock(blocking=True):
        job = store.latest()
        if job and job['id'] == job_id and job['state'] in ('downloading', 'verifying', 'installing'):
            recover_interrupted(store, prefix, job, private_directory(store.root / 'jobs' / job_id))
            return
        if not job or job['id'] != job_id or not (job['state'] == 'queued' or
                job['state'] == 'unknown' and job['code'] == 'UPGRADE_START_NOT_CONFIRMED'):
            return
        stage = private_directory(store.root / 'jobs' / job_id)
        installed = lambda: json.loads((prefix / 'app/VERSION.json').read_text())['build_id']
        phase = 'queued'
        operator_authorized = False
        local_input = None
        baseline = None
        store.detail(job_id, phase=phase, rollback='not_needed', health='unverified')
        try:
            config = load_channel(prefix)
            if '*' not in config['operators'] and job['owner'] not in config['operators']:
                raise ValueError('UPGRADE_OPERATOR_REVOKED')
            operator_authorized = True
            local_input=store.get('input:'+job_id)
            if local_input is not None:
                if (not isinstance(local_input,dict) or set(local_input)!={'kind','sha256'}
                        or local_input.get('kind')!='signed_local'
                        or local_input.get('sha256')!=job['package_sha256']):
                    raise ValueError('UPGRADE_LOCAL_INPUT_INVALID')
                from server.upgrade_control import read_signed_local_package
                package_bytes=read_signed_local_package(stage/'package.zip',private=True)
                if hashlib.sha256(package_bytes).hexdigest()!=local_input['sha256']:
                    raise ValueError('UPGRADE_LOCAL_PACKAGE_CHANGED')
            else:
                if job['package_sha256']:
                    raise ValueError('UPGRADE_LOCAL_INPUT_MISSING')
                # Import the literal env parser under a unique name: the installer
                # subprocess loads its own verified deployment modules later.
                spec = importlib.util.spec_from_file_location('upgrade_env', APP / 'deploy/common.py')
                common = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(common)
                env = common.effective_env(common.read_env(prefix / 'config/xunjia.env'), prefix, APP)
                os.environ['XUNJIA_EGRESS_GATEWAY'] = env.get('XUNJIA_EGRESS_GATEWAY', '')
                connection_path = Path(env['XUNJIA_INSTITUTION_CONFIG'])
                from relay.file_gateway_connection import protected_auth_path, resolve_tls_files, connection_client
                from relay.file_gateway import GatewayAuth
                if connection_path.stat().st_mode & 0o077:
                    raise ValueError('INSTITUTION_CONFIG_NOT_PRIVATE')
                connection = resolve_tls_files(json.loads(connection_path.read_text()), connection_path.parent)
                auth = GatewayAuth.from_file(protected_auth_path(connection_path, connection['auth_file']))
                client = connection_client(connection, auth, path=config['queue'])
                client.timeout = 60
                pending = client.pending()
                if type(pending) is not int or pending < 0:
                    raise ValueError('UPGRADE_PENDING_INVALID')
                if pending > 1:
                    raise ValueError('UPGRADE_MULTIPLE_PENDING_PACKAGES')
                if pending == 0:
                    store.update(job_id, 'empty')
                    event(store, job_id, 'empty', 'UPGRADE_QUEUE_EMPTY')
                    return
                phase = 'downloading'
                store.update(job_id, phase, code='')
                store.detail(job_id, phase=phase)
                event(store, job_id, phase, 'UPGRADE_DOWNLOAD_STARTED')
                file = client.download()  # Consuming operation: NO implicit retry.
                if file is None:
                    store.update(job_id, 'empty')
                    return
                package_bytes=file.content
                atomic_bytes(stage / 'package.zip', package_bytes)
            phase = 'verifying'
            store.update(job_id, phase, package_sha256=hashlib.sha256(package_bytes).hexdigest())
            store.detail(job_id, phase=phase)
            event(store, job_id, phase, 'UPGRADE_PACKAGE_STORED', package_sha256=hashlib.sha256(package_bytes).hexdigest())
            from relay.upgrade_package import verify_package
            manifest, source = verify_package(package_bytes, config['public_key'].encode('ascii'),
                                              config['site_id'], installed())
            target_build = manifest['target_build']
            store.update(job_id, phase, target_build=target_build)
            event(store, job_id, phase, 'UPGRADE_SIGNATURE_VERIFIED', target_build=target_build)
            if installed() == target_build:
                # Duplicate delivery is harmless, but is not a new install.
                store.update(job_id, 'succeeded', code='ALREADY_INSTALLED')
                event(store, job_id, 'succeeded', 'ALREADY_INSTALLED')
                return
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
            atomic_bytes(stage / 'baseline.json', json.dumps(baseline).encode())
            store.detail(job_id, phase='preflight', previous_build=baseline['build_id'], health='ready')
            event(store, job_id, 'preflight', 'UPGRADE_PREFLIGHT_PASSED', previous_build=baseline['build_id'])
            phase = 'installing'
            store.update(job_id, phase)
            store.detail(job_id, phase=phase, health='unverified')
            event(store, job_id, phase, 'UPGRADE_INSTALL_STARTED')
            token = CURRENT_JOB.set(job_id)
            try:
                result = apply_capsule(stage, base, prefix, apply=True)
            finally:
                CURRENT_JOB.reset(token)
            if result.get('build_id') != target_build or installed() != target_build:
                raise ValueError('UPGRADE_TARGET_MISMATCH')
            store.set('base_bundle', str(target_bundle))
            store.update(job_id, 'succeeded', result=json.dumps(result))
            store.detail(job_id, phase='succeeded', rollback='not_needed', health='ready', previous_build=baseline['build_id'])
            event(store, job_id, 'succeeded', 'UPGRADE_SUCCEEDED', target_build=target_build, health='ready')
        except Exception as exc:
            # An ambiguous consumed download or an interrupted installer needs
            # reconciliation, never another automatic download/apply attempt.
            state = 'unknown' if phase in ('downloading', 'installing') else 'failed'
            code = str(exc)
            if not re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', code):
                code = 'UPGRADE_' + type(exc).__name__.upper()
            event(store, job_id, phase, code)
            store.detail(job_id, phase=phase, code=code)
            if phase == 'installing' and baseline is not None and not isinstance(exc, InstallerNotStopped):
                store.detail(job_id, phase='rolling_back', rollback='running')
                event(store, job_id, 'rolling_back', 'UPGRADE_RECOVERY_STARTED', previous_build=baseline['build_id'])
                try:
                    restored = recover_job(prefix, job_id, baseline)
                    outcome_code = 'UPGRADE_ROLLBACK_SUCCEEDED' if restored['rollback'] == 'restored' else 'UPGRADE_FAILED_OLD_VERSION_HEALTHY'
                    store.update(job_id, 'failed', code=outcome_code)
                    store.detail(job_id, phase='failed', **restored, code=code)
                    event(store, job_id, 'failed', outcome_code, **restored)
                    return
                except Exception as recovery_error:
                    raw_reason = getattr(recovery_error, 'code', '')
                    reason = raw_reason if isinstance(raw_reason, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,100}', raw_reason) else 'RECOVERY_CHECK_FAILED'
                    store.set('recovery:' + job_id, {'attempts':1, 'state':'pending', 'original_code':reason, 'code':reason})
                    store.detail(job_id, phase='failed', rollback='failed', health='unverified')
                    event(store, job_id, 'failed', 'UPGRADE_ROLLBACK_FAILED')
                    event(store, job_id, 'recovery', reason)
                    store.update(job_id, 'unknown', code='UPGRADE_ROLLBACK_FAILED')
                    return
            if isinstance(exc, InstallerNotStopped):
                store.detail(job_id, rollback='unknown', health='unverified')
            store.update(job_id, state, code=code)
        finally:
            register_artifact(store, stage, 'job')
            try:
                from server.upgrade_automation import upload_log
                if operator_authorized and local_input is None and not job['package_sha256']:upload_log(prefix,job_id)
            except Exception:pass


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--job', required=True)
    args = parser.parse_args()
    run(args.prefix, args.job)
