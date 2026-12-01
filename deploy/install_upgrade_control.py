"""Install the persistent control runtime before any business stop or DDL."""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from contextlib import ExitStack

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DeployError, atomic_json, fsync_dir, safe_prefix, safe_service, sha256, verify_bundle
from manager import Manager, install_offline_dependencies, lock_private_file, process_owns_listener, run
from sysutil import exclusive_lock, file_digest, parse_properties, verified_once
from control_bootstrap import restore_bootstrap
import mount_xunjia

UNIT = 'xunjia-upgrade-control.service'
CONTROL_UNIT_DIR = Path('/etc/systemd/system')


def _existing_control(prefix, unit_dir):
    """Read the old identity while its prefix and metadata are still in place."""
    from upgrade_supervisor import unit_status, unit_quiescent
    root, unit = prefix / 'control', unit_dir / UNIT
    status = unit_status(UNIT)
    if status.get('Id') != UNIT or (status.get('LoadState') != 'not-found' and
            (status.get('Names', UNIT).split() != [UNIT] or status.get('DropInPaths'))):
        raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
    if not root.exists() and not root.is_symlink() and not unit.exists() and not unit.is_symlink():
        if status.get('LoadState') != 'not-found' or not unit_quiescent(UNIT, status):
            raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
        return None
    if root.resolve() != root or not root.is_dir() or unit.parent.resolve() != unit.parent:
        raise DeployError('CONTROL_PATH_SYMLINK')
    if unit.is_symlink() or not unit.is_file() or unit.read_bytes() != unit_text(prefix):
        raise DeployError('CONTROL_SERVICE_ALREADY_EXISTS_UNREVIEWED')
    current, installed = root / 'current', root / 'installed.json'
    if installed.is_symlink() or not installed.is_file() or not current.is_symlink():
        raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
    previous = current.resolve()
    if previous.parent != root / 'releases' or not previous.is_dir() or not re.fullmatch('[0-9a-f]{64}', previous.name):
        raise DeployError('CONTROL_CURRENT_UNREVIEWED')
    expected = {'build_id': previous.name, 'prefix': str(prefix), 'unit': UNIT}
    if json.loads(installed.read_text()) != expected:
        raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
    for entry in (root / 'bootstrap.py', previous / 'deploy/upgrade_daemon.py'):
        if entry.is_symlink() or not entry.is_file() or entry.resolve() != entry:
            raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
    version = previous / 'VERSION.json'
    if version.is_symlink() or not version.is_file() or json.loads(version.read_text()).get('build_id') != previous.name:
        raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
    if status.get('LoadState') != 'not-found':
        executable = str(root / 'venv/bin/python')
        arguments = executable + ' -I -B ' + str(root / 'bootstrap.py') + ' --prefix ' + str(prefix)
        command = status.get('ExecStart', '')
        if (status.get('FragmentPath') != str(unit)
                or re.findall(r'(?:^|[ {;])path=([^ ;}]+)', command) != [executable]
                or [arg.strip() for arg in re.findall(r'argv\[\]=([^;]+)', command)] != [arguments]):
            raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
        if status.get('ActiveState') not in ('active', 'inactive', 'failed'):
            raise DeployError('CONTROL_SERVICE_TRANSITIONING')
    return {'status': status, 'build_id': previous.name, 'unit_sha256': sha256(unit),
            'metadata_sha256': sha256(installed)}


def stop_existing_control(prefix, *, unit_dir=None):
    """Fresh-only stop; caller keeps fresh_upgrade_guard through isolation."""
    from upgrade_supervisor import unit_quiescent, InstallerNotStopped
    prefix = safe_prefix(prefix)
    unit_dir = Path(unit_dir) if unit_dir is not None else CONTROL_UNIT_DIR
    try:
        before = _existing_control(prefix, unit_dir)
        if before is None:
            return {'present': False, 'stopped': True}
        with ExitStack() as locks:
            lock_private_file(locks, prefix / 'control/activation.lock',
                              unsafe_parent='CONTROL_PATH_SYMLINK', unsafe_file='CONTROL_LOCK_UNPROVEN')
            current = _existing_control(prefix, unit_dir)
            identity_fields = ('Id','Names','FragmentPath','DropInPaths','ExecStart','MainPID','ControlPID',
                               'ActiveState','ControlGroup','InvocationID','ExecMainStartTimestampMonotonic')
            if (current is None or any(current[key] != before[key] for key in ('build_id','unit_sha256','metadata_sha256'))
                    or any(current['status'].get(key) != before['status'].get(key) for key in identity_fields)):
                raise DeployError('CONTROL_PREVIOUS_IDENTITY_CHANGED')
            if before['status'].get('LoadState') != 'not-found':
                run(['/usr/bin/systemctl', 'stop', UNIT], timeout=45)
            after = _existing_control(prefix, unit_dir)
            if (after is None or any(after[key] != before[key] for key in ('build_id','unit_sha256','metadata_sha256'))
                    or not unit_quiescent(UNIT, after['status'])):
                raise DeployError('CONTROL_STOP_NOT_CONFIRMED')
            return {key: value for key, value in before.items() if key != 'status'} | {
                'present': True, 'stopped': True, 'was_active': before['status'].get('ActiveState') == 'active'}
    except BlockingIOError:
        raise DeployError('CONTROL_OPERATION_BUSY') from None
    except InstallerNotStopped:
        raise DeployError('CONTROL_STOP_NOT_CONFIRMED') from None


def _business_stopped(prefix, name):
    from upgrade_supervisor import unit_status, unit_quiescent, InstallerNotStopped
    name = safe_service(name)
    state = unit_status(name)
    if state.get('Id') != name or (state.get('LoadState') != 'not-found' and
            (state.get('Names', name).split() != [name] or state.get('DropInPaths'))):
        return False
    if state.get('LoadState') != 'not-found':
        command = state.get('ExecStart', '')
        script = str(prefix / 'app/deploy/start.sh')
        paths = re.findall(r'(?:^|[ {;])path=([^ ;}]+)', command)
        arguments = [arg.strip() for arg in re.findall(r'argv\[\]=([^;]+)', command)]
        direct = paths == [script] and arguments == [script]
        wrapped = paths in (['/bin/bash'], ['/usr/bin/bash']) and arguments == [paths[0]+' '+script]
        if not (direct or wrapped):
            return False
    try:
        return unit_quiescent(name, state)
    except InstallerNotStopped:
        return False


def unit_text(prefix):
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', str(prefix)):
        raise DeployError('CONTROL_PREFIX_UNSAFE_FOR_SYSTEMD')
    root = prefix / 'control'
    return ('[Unit]\nDescription=Xunjia persistent upgrade control\nAfter=network.target\n'
            '[Service]\nType=simple\nUMask=0077\n'
            f'ExecStart={root}/venv/bin/python -I -B {root}/bootstrap.py --prefix {prefix}\n'
            'Restart=always\nRestartSec=5\nKillMode=control-group\nTimeoutStopSec=30\n'
            '[Install]\nWantedBy=multi-user.target\n').encode('ascii')


def private_root(path):
    if path.resolve() != path:
        raise DeployError('CONTROL_PATH_SYMLINK')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def probe(prefix, build):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:18771/health', timeout=3) as response:
        value = json.loads(response.read(16384))
    if value != {'ok': True, 'service': 'xunjia-upgrade-control', 'prefix': str(prefix), 'build_id': build}:
        raise DeployError('CONTROL_HEALTH_IDENTITY_MISMATCH')


def owns_listener(pid):
    if not pid or not pid.isdigit() or pid == '0':
        return False
    return process_owns_listener(pid, 18771)


def owns_child_listener(pid, runtime):
    if not pid or not pid.isdigit() or pid=='0':return False
    for child in Path('/proc',pid,'task',pid,'children').read_text().split():
        command=Path('/proc',child,'cmdline').read_bytes().split(b'\0')
        if str(runtime/'deploy/upgrade_daemon.py').encode() in command and owns_listener(child):return True
    return False


def control_lock(path):
    return exclusive_lock(path)


def prepare_runtime(bundle, prefix, build):
    root = private_root(prefix / 'control')
    with control_lock(root / 'preparation.lock') as fd:
        return _prepare_runtime(bundle, prefix, build, fd)


def _runtime_files(bundle):
    files = {Path('VERSION.json'): bundle / 'VERSION.json'}
    files.update({Path('deploy') / p.name: p for p in (bundle / 'deploy').iterdir() if p.is_file()})
    relay = bundle / 'app/relay'
    files.update({Path('relay') / p.relative_to(relay): p for p in relay.rglob('*') if p.is_file()})
    for path in (bundle / 'app/server').iterdir():
        if path.is_file() and (path.name in ('__init__.py', 'auth.py', 'quote_credentials.py', 'quote_deployment.py') or path.name.startswith('upgrade_')):
            files[Path('server') / path.name] = path
    return files


def _claim_preparation(bundle, root, runtime, staging, build, expected):
    """Journal this preparation; resume only an identical one whose owner ended."""
    from process_identity import owner_identity, owner_state
    journal = root / 'preparation.json'
    if journal.is_symlink():raise DeployError('CONTROL_PREPARATION_UNSAFE')
    claim = {'build': build, 'files': expected, 'requirements': sha256(bundle / 'requirements.lock')}
    old = json.loads(journal.read_text()) if journal.exists() else None
    if old and old.get('phase') != 'ready':
        if any(old.get(key) != value for key, value in claim.items()):
            raise DeployError('CONTROL_PREPARATION_IDENTITY_CHANGED')
        if old.get('owner') != owner_identity() and owner_state(old.get('owner')) != 'ended':
            raise DeployError('CONTROL_PREPARATION_OWNER_UNPROVEN')
        active = root / 'current'
        activation = root / 'activation.json'
        activation_pending = activation.exists() and json.loads(activation.read_text()).get('phase') not in ('COMMITTED', 'ROLLED_BACK')
        if (activation_pending or active.is_symlink() and active.resolve()==runtime
                or old.get('venv_owned') and not (root / 'venv-ready.json').exists()
                and (active.exists() or active.is_symlink())):
            raise DeployError('CONTROL_PREPARATION_ACTIVATION_CONFLICT')
        for target, owned in ((staging, old.get('staging_owned')),
                              (root / 'venv', old.get('venv_owned') and not (root / 'venv-ready.json').exists())):
            if not owned or not target.exists() and not target.is_symlink():continue
            if target.is_symlink() or target.resolve() != target or not target.is_dir():
                raise DeployError('CONTROL_PREPARATION_PATH_UNSAFE')
            shutil.rmtree(target)
    elif staging.exists() or (not (root / 'venv-ready.json').exists() and (root / 'venv').exists()):
        raise DeployError('CONTROL_PYTHON_PREPARATION_INTERRUPTED')
    claim.update(owner=owner_identity(), phase='preparing', staging_owned=not runtime.exists(),
                 venv_owned=not (root / 'venv-ready.json').exists())
    atomic_json(journal, claim)
    return journal, claim


def _require_preparation_space(bundle, root, files):
    required = sum(source.stat().st_size for source in files.values())
    if not (root / 'venv-ready.json').exists():
        import zipfile
        for directory in (bundle / 'wheels/common', bundle / 'wheels' / platform.machine()):
            for wheel in directory.glob('*.whl'):
                with zipfile.ZipFile(wheel) as archive:
                    required += sum(item.file_size for item in archive.infolist())
    if shutil.disk_usage(root).free < required + 256 * 1024 * 1024:
        raise DeployError('CONTROL_DISK_SPACE_INSUFFICIENT')


def _stage_runtime(releases, runtime, staging, files, expected):
    if runtime.exists():
        if runtime.resolve() != runtime:
            raise DeployError('CONTROL_RUNTIME_SYMLINK')
        actual = {str(path.relative_to(runtime)): file_digest(path) for path in runtime.rglob('*') if path.is_file()}
        if any(path.is_symlink() for path in runtime.rglob('*')) or actual != expected:
            raise DeployError('CONTROL_RUNTIME_CHANGED')
        return
    if staging.exists():
        raise DeployError('CONTROL_RUNTIME_PREPARATION_INTERRUPTED')
    staging.mkdir(mode=0o700)
    for name, source in files.items():
        destination = staging / name
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with destination.open('xb') as stream:
            stream.write(source.read_bytes()); stream.flush(); os.fsync(stream.fileno())
        destination.chmod(0o600)
    os.replace(staging, runtime)
    fsync_dir(releases)


def _prepare_venv(bundle, prefix, root, prepare_run):
    python = root / 'venv/bin/python'
    ready = root / 'venv-ready.json'
    if ready.is_symlink() or (root / 'venv').is_symlink():
        raise DeployError('CONTROL_PYTHON_SYMLINK')
    if not ready.exists():
        if (root / 'venv').exists():
            raise DeployError('CONTROL_PYTHON_PREPARATION_INTERRUPTED')
        base = Manager(bundle, prefix).python_base()
        if base.resolve().is_relative_to(prefix / 'releases'):
            raise DeployError('CONTROL_PYTHON_MUST_BE_STABLE')
        prepare_run([str(base), '-m', 'venv', str(root / 'venv')])
        env = {k: v for k, v in os.environ.items() if not k.startswith(('XUNJIA_', 'QB_', 'PIP_', 'PYTHON'))}
        env.update(PIP_NO_INDEX='1', PIP_DISABLE_PIP_VERSION_CHECK='1', PYTHONNOUSERSITE='1')
        install_offline_dependencies(bundle, python, env, prepare_run, timeout=900)
        atomic_json(ready, {'requirements_sha256': sha256(bundle / 'requirements.lock'), 'base': str(base.resolve())})
    else:
        saved = json.loads(ready.read_text())
        if saved['requirements_sha256'] != sha256(bundle / 'requirements.lock'):
            raise DeployError('CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED')
        if str(python.resolve()) != saved['base']:
            raise DeployError('CONTROL_PYTHON_BASE_CHANGED')
    return python


def _prepare_runtime(bundle, prefix, build, lock_fd):
    from functools import partial
    # Children retain the preparation lock if their parent dies mid-install.
    prepare_run = partial(run, pass_fds=(lock_fd,))
    root = private_root(prefix / 'control')
    releases = private_root(root / 'releases')
    runtime = releases / build
    staging = releases / (build + '.preparing')
    files = _runtime_files(bundle)
    expected = {str(name): file_digest(source) for name, source in files.items()}
    journal, claim = _claim_preparation(bundle, root, runtime, staging, build, expected)
    _require_preparation_space(bundle, root, files)
    _stage_runtime(releases, runtime, staging, files, expected)
    python = _prepare_venv(bundle, prefix, root, prepare_run)
    # Import the standalone entrypoint, never server.app, with this stable Python.
    prepare_run([str(python), '-I', '-B', str(runtime / 'deploy/upgrade_daemon.py'), '--help'])
    claim['phase'] = 'ready'
    atomic_json(journal, claim)
    return root, runtime

def validate_install_mode(mode, business_service):
    if mode not in ('running', 'full') or mode == 'full' and business_service is None:
        raise DeployError('CONTROL_INSTALL_MODE_INVALID')
    if mode == 'full':
        safe_service(business_service)


def install(bundle, prefix, *, config_dir=Path('/etc/nginx'), unit_dir=Path('/etc/systemd/system'),
            mode='running', business_service=None, authorization=None):
    validate_install_mode(mode, business_service)
    prefix=safe_prefix(prefix);root=private_root(prefix/'control')
    with control_lock(root / 'activation.lock'):
        return _install(bundle,prefix,config_dir=config_dir,unit_dir=unit_dir,mode=mode,business_service=business_service,
                        authorization=authorization)


def _install(bundle, prefix, *, config_dir=Path('/etc/nginx'), unit_dir=Path('/etc/systemd/system'),
             mode='running', business_service=None, authorization=None):
    validate_install_mode(mode, business_service)
    bundle, prefix = Path(bundle), safe_prefix(prefix)
    version = verified_once(bundle, verify_bundle)
    from control_contract import FROZEN, bootstrap_bytes, check_installed
    try:
        replacements = check_installed(bundle, prefix, installing=True, authorization=authorization)['bootstrap_replacements']
    except ValueError as exc:
        raise DeployError(str(exc)) from None
    build = version['build_id']
    if not re.fullmatch('[0-9a-f]{64}', build):
        raise DeployError('CONTROL_BUILD_INVALID')
    mount_xunjia.plan(config_dir,bundle/'deploy',backend=mount_xunjia.configured_backend(prefix,bundle),backup_root=prefix/'state/nginx-mount')
    job_id = _record_recovery_job(prefix, build)
    root, runtime = prepare_runtime(bundle, prefix, build)
    from control_bootstrap import owner_identity
    _place_frozen_bootstrap(bundle, root, replacements, FROZEN, bootstrap_bytes)
    desired = unit_text(prefix)
    unit = Path(unit_dir) / UNIT
    journal = root / 'activation.json'
    record = _activation_record(prefix, root, runtime, unit, desired, journal, job_id=job_id, config_dir=config_dir,
                                mode=mode, business_service=business_service, replacements=replacements,
                                owner=owner_identity())
    if record['bootstrap'] and record['active']:
        quiesce_old_supervisor(root, unit)
    atomic_json(journal, record)
    try:
        replace_bootstrap(bundle, root, record['bootstrap'])
        options = {'mode': mode, 'business_service': business_service} if mode == 'full' else {}
        result = activate(bundle, prefix, root, runtime, build, config_dir, unit_dir, **options)
        record=json.loads(journal.read_text())
        atomic_json(journal, {**record, 'phase': 'COMMITTED'})
        return result
    except BaseException:
        try:
            record=json.loads(journal.read_text())
            rollback_activation(prefix, root, unit, desired, record)
            atomic_json(journal, {**record, 'phase': 'ROLLED_BACK'})
        except BaseException:
            atomic_json(journal, {**record, 'phase': 'RECOVERY_REQUIRED'})
            raise DeployError('CONTROL_ACTIVATION_ROLLBACK_UNCONFIRMED') from None
        raise


def _record_recovery_job(prefix, build):
    """Bind this control installation to the running upgrade job's saved baseline, if any."""
    job_id = os.environ.get('XUNJIA_UPGRADE_JOB_ID', '')
    if job_id:
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise DeployError('INVALID_UPGRADE_JOB')
        stage = prefix / 'state/upgrade/jobs' / job_id
        if stage.resolve() != stage or not (stage / 'baseline.json').is_file():
            raise DeployError('CONTROL_RECOVERY_BASELINE_REQUIRED')
        atomic_json(stage / 'control-recovery.json', {'job_id': job_id, 'build_id': build})
    return job_id


def _place_frozen_bootstrap(bundle, root, replacements, frozen, bootstrap_bytes):
    # Frozen bootstrap is deliberately outside the selectable candidate tree.
    for name, source in frozen.items():
        destination=root/name;data=bootstrap_bytes(bundle,source)
        if destination.parent.resolve()!=destination.parent or destination.is_symlink():
            raise DeployError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        if destination.exists() and destination.read_bytes()!=data and (
                replacements.get(name, {}).get('before')!=sha256(destination)):
            raise DeployError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        if not destination.exists():
            destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            mount_xunjia.atomic_write(destination,data)


def _activation_record(prefix, root, runtime, unit, desired, journal, *, job_id, config_dir, mode,
                       business_service, replacements, owner):
    """Review the existing unit/current/journal, finish an interrupted activation, describe this one."""
    current, installed = root / 'current', root / 'installed.json'
    if unit.is_symlink() or (unit.exists() and unit.read_bytes() != desired):
        raise DeployError('CONTROL_SERVICE_ALREADY_EXISTS_UNREVIEWED')
    if installed.is_symlink():
        raise DeployError('CONTROL_METADATA_SYMLINK')
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve().parent != root / 'releases':
            raise DeployError('CONTROL_CURRENT_UNREVIEWED')
    from upgrade_supervisor import unit_status
    if journal.is_symlink():
        raise DeployError('CONTROL_METADATA_SYMLINK')
    if journal.exists():
        interrupted = json.loads(journal.read_text())
        if interrupted.get('phase') not in ('COMMITTED', 'ROLLED_BACK'):
            rollback_activation(prefix, root, unit, desired, interrupted)
            atomic_json(journal, {**interrupted, 'phase': 'ROLLED_BACK'})
    status = unit_status(UNIT)
    if status.get('Id') != UNIT:
        raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
    if status.get('LoadState') != 'not-found':
        if status.get('FragmentPath') != str(unit) or not unit.exists():
            raise DeployError('CONTROL_SERVICE_ALREADY_EXISTS_UNREVIEWED')
        if status.get('ActiveState') not in ('active', 'inactive', 'failed'):
            raise DeployError('CONTROL_SERVICE_TRANSITIONING')
    record = {'phase': 'PREPARED', 'target': str(runtime), 'owner': owner,
              'config_dir': str(config_dir), 'nginx': None, 'job_id': job_id,
              'previous': str(current.resolve()) if current.is_symlink() else None,
              'installed': json.loads(installed.read_text()) if installed.exists() else None,
              'unit_existed': unit.exists(), 'active': status.get('ActiveState') == 'active',
              'enabled': status.get('UnitFileState') == 'enabled', 'install_mode': mode,
              'business_service': business_service,
              'bootstrap': [{'path': name, **change} for name, change in sorted(replacements.items())]}
    if record['active'] and (record['previous'] is None or record['installed'] is None):
        raise DeployError('CONTROL_PREVIOUS_IDENTITY_UNPROVEN')
    return record


def quiesce_old_supervisor(root, unit):
    """A legacy in-memory supervisor must not recover a new bootstrap journal."""
    from upgrade_supervisor import unit_status, unit_quiescent
    prior=unit_status(UNIT)
    if (prior.get('Id')!=UNIT or prior.get('FragmentPath')!=str(unit)
            or prior.get('ActiveState')!='active'):
        raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
    # The installer owns activation.lock. Even a killed installer releases it;
    # systemd then starts the service from the stable file actually on disk.
    # This job is harmless when activation or inline rollback already started it.
    run(['/usr/bin/systemd-run','--quiet','--collect','/usr/bin/flock','--exclusive','--close',
         str(root/'activation.lock'),'/usr/bin/systemctl','start',UNIT],timeout=15)
    run(['/usr/bin/systemctl','stop',UNIT],timeout=45)
    if not unit_quiescent(UNIT,unit_status(UNIT)):
        raise DeployError('CONTROL_STOP_NOT_CONFIRMED')


def replace_bootstrap(bundle, root, changes):
    """Apply journaled, signed bootstrap replacements; the old bytes are kept for rollback."""
    from control_contract import FROZEN, bootstrap_bytes
    if not changes:
        return
    saved = private_root(root / 'bootstrap-previous')
    # If the machine stops after any helper replacement, the process started
    # on reboot must already understand the new recovery record.
    for change in sorted(changes,key=lambda item:item['path']!='bootstrap.py'):
        destination = root / change['path']
        data = bootstrap_bytes(bundle, FROZEN[change['path']])
        if sha256(destination) == change['after']:
            continue
        if sha256(destination) != change['before']:
            raise DeployError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        backup = saved / change['before']
        if not backup.exists():
            mount_xunjia.atomic_write(backup, destination.read_bytes())
        if sha256(backup) != change['before']:
            raise DeployError('CONTROL_BOOTSTRAP_BACKUP_INVALID')
        mount_xunjia.atomic_write(destination, data, destination)


def rollback_activation(prefix, root, unit, desired, record):
    from upgrade_supervisor import unit_status, unit_quiescent
    current, installed = root / 'current', root / 'installed.json'
    expected = Path(record['target'])
    if expected.resolve() != expected or expected.parent != root / 'releases' or not re.fullmatch('[0-9a-f]{64}', expected.name):
        raise DeployError('CONTROL_ACTIVATION_TARGET_INVALID')
    if record['previous'] is not None and not current.is_symlink():
        raise DeployError('CONTROL_CURRENT_CHANGED_NO_OVERWRITE')
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve() not in (expected, Path(record['previous'] or record['target'])):
            raise DeployError('CONTROL_CURRENT_CHANGED_NO_OVERWRITE')
    if unit.exists() and (unit.is_symlink() or unit.read_bytes() != desired):
        raise DeployError('CONTROL_UNIT_CHANGED_NO_OVERWRITE')
    expected_metadata = {'build_id': expected.name, 'prefix': str(prefix), 'unit': UNIT}
    if installed.is_symlink() or (installed.exists() and json.loads(installed.read_text()) not in (record['installed'], expected_metadata)):
        raise DeployError('CONTROL_METADATA_CHANGED_NO_OVERWRITE')
    from control_bootstrap import restore_routes
    restore_routes(prefix, record)
    status = unit_status(UNIT)
    if status.get('Id') != UNIT or (status.get('LoadState') != 'not-found' and status.get('FragmentPath') != str(unit)):
        raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
    if status.get('LoadState') != 'not-found':
        run(['/usr/bin/systemctl', 'stop', UNIT], timeout=45)
        if not unit_quiescent(UNIT, unit_status(UNIT)):
            raise DeployError('CONTROL_STOP_NOT_CONFIRMED')
    restore_bootstrap(root, record.get('bootstrap'))
    if record['previous']:
        previous = Path(record['previous'])
        if previous.resolve() != previous or previous.parent != root / 'releases':
            raise DeployError('CONTROL_PREVIOUS_INVALID')
        temp = root / 'current.rollback'
        if temp.exists() or temp.is_symlink():
            raise DeployError('CONTROL_ROLLBACK_STAGING_EXISTS')
        temp.symlink_to(previous, target_is_directory=True)
        os.replace(temp, current)
    elif current.is_symlink():
        current.unlink()
    fsync_dir(root)
    if record['installed'] is None:
        if installed.exists():installed.unlink()
    else:
        atomic_json(installed, record['installed'])
    if not record['enabled'] and (unit.exists() or status.get('LoadState') != 'not-found'):
        run(['/usr/bin/systemctl', 'disable', UNIT], timeout=30)
    if not record['unit_existed'] and unit.exists():
        unit.unlink(); fsync_dir(unit.parent)
    run(['/usr/bin/systemctl', 'daemon-reload'], timeout=30)
    if record['active']:
        run(['/usr/bin/systemctl', 'start', UNIT], timeout=45)
        await_control(lambda: probe(prefix, record['installed']['build_id']), 'CONTROL_PREVIOUS_HEALTH_UNCONFIRMED')


def await_control(check, timeout_code):
    deadline = time.monotonic() + 30
    while True:
        try:
            check()
            return
        except (OSError, ValueError, DeployError) as exc:
            if isinstance(exc, DeployError) and exc.code == 'CONTROL_HEALTH_IDENTITY_MISMATCH':
                raise
            if time.monotonic() >= deadline:
                raise DeployError(timeout_code) from None
            time.sleep(.5)


def activate(bundle, prefix, root, runtime, build, config_dir, unit_dir, *, mode='running', business_service=None):
    validate_install_mode(mode, business_service)
    desired = unit_text(prefix)
    unit = Path(unit_dir) / UNIT
    if unit.is_symlink() or (unit.exists() and unit.read_bytes() != desired):
        raise DeployError('CONTROL_SERVICE_ALREADY_EXISTS_UNREVIEWED')
    current = root / 'current'
    if current.exists() or current.is_symlink():
        if not current.is_symlink() or current.resolve().parent != root / 'releases':
            raise DeployError('CONTROL_CURRENT_UNREVIEWED')
    changed = not current.is_symlink() or current.resolve() != runtime
    if changed:
        temp = root / 'current.new'
        if temp.exists() or temp.is_symlink():
            raise DeployError('CONTROL_CURRENT_PREPARATION_INTERRUPTED')
        temp.symlink_to(runtime, target_is_directory=True)
        os.replace(temp, current); fsync_dir(root)
    if not unit.exists():
        mount_xunjia.atomic_write(unit, desired)
    atomic_json(root / 'installed.json', {'build_id': build, 'prefix': str(prefix), 'unit': UNIT})
    run(['/usr/bin/systemctl', 'daemon-reload'], timeout=30)
    run(['/usr/bin/systemctl', 'enable', UNIT], timeout=30)
    run(['/usr/bin/systemctl', 'restart' if changed else 'start', UNIT], timeout=45)
    def check_running_control():
        fields = parse_properties(run(['/usr/bin/systemctl', 'show', UNIT], timeout=10))
        if (fields.get('Id') != UNIT or fields.get('FragmentPath') != str(unit)
                or fields.get('ActiveState') != 'active'
                or str(root / 'bootstrap.py') not in fields.get('ExecStart', '')
                or not (owns_listener(fields.get('MainPID', '')) or owns_child_listener(fields.get('MainPID', ''), runtime))):
            raise DeployError('CONTROL_SERVICE_IDENTITY_UNPROVEN')
        probe(prefix, build)
    await_control(check_running_control, 'CONTROL_SERVICE_NOT_READY')
    backend = mount_xunjia.configured_backend(prefix,bundle)
    _site, original_site, _files = mount_xunjia.plan(config_dir,bundle/'deploy',backend=backend,backup_root=prefix/'state/nginx-mount')
    site_host = mount_xunjia.portal_host(original_site)
    binary = mount_xunjia.running_nginx(config_dir)
    root_hash = entry_hash = None
    portal_proof = None
    entry_status = 200; entry_proof = 'available'
    def check(phase):
        nonlocal root_hash, portal_proof, entry_hash, entry_status, entry_proof
        if phase == 'before':
            root_hash, portal_proof = mount_xunjia.portal_identity(site_host)
            try:
                entry_hash = mount_xunjia.digest(mount_xunjia.http_read('/xunjia/', site_host)[1])
            except urllib.error.HTTPError as exc:
                if mode != 'full' or exc.code not in (404, 502, 503, 504):
                    raise
                if b'/xunjia' not in original_site:
                    entry_proof = 'route_absent'
                elif _business_stopped(prefix, business_service):
                    entry_proof = 'business_stopped'
                else:
                    raise
                entry_status = exc.code
                exc.close()
            probe(prefix, build)
            return
        expected = (runtime / 'deploy/upgrade-recovery.html').read_bytes()
        deadline = time.monotonic() + 12
        while True:
            try:
                mount_xunjia.verify_portal(site_host, portal_proof)
                probe(prefix, build)
                if mount_xunjia.http_read('/xunjia/upgrade-recovery', site_host)[1] != expected:
                    raise DeployError('CONTROL_NGINX_ROUTE_NOT_READY')
                return
            except (urllib.error.URLError, TimeoutError, ConnectionError, DeployError) as exc:
                if isinstance(exc, DeployError) and exc.code != 'CONTROL_NGINX_ROUTE_NOT_READY':
                    raise
                if isinstance(exc, urllib.error.HTTPError):
                    if exc.code not in (404, 502, 503, 504):
                        raise
                    exc.close()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                # nginx reload only signals its master. Recheck the read-only
                # route while workers switch; never repeat activation or DDL.
                time.sleep(min(.1, remaining))
    def persist(route):
        route.update(root_sha256=root_hash, entry_sha256=entry_hash, install_mode=mode, portal_host=site_host,
                     entry_http_status=entry_status, entry_preflight=entry_proof)
        journal=root/'activation.json';record=json.loads(journal.read_text())
        atomic_json(journal,{**record,'nginx':route})
    try:
        with mount_xunjia.rendered_snippets(config_dir,bundle/'deploy',backend,prefix/'state/nginx-mount') as snippets:
            mounted = mount_xunjia.apply(config_dir, snippets, prefix / 'state/nginx-mount',
                lambda operation: mount_xunjia.nginx_run(binary, config_dir / 'nginx.conf', operation), check, persist=persist)
    except mount_xunjia.MountError as exc:
        raise DeployError(str(exc)) from exc
    return {'status': 'CONTROL_READY', 'build_id': build, 'nginx': mounted}
