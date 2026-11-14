"""Bounded exact-unit installer lifecycle, separate from the recovery worker."""
from pathlib import Path
import re
import subprocess
import time


class InstallerNotStopped(RuntimeError):
    pass


def validate_unit(unit, status, prefix=None):
    if not re.fullmatch(r'xunjia-upgrade-(?:apply-)?[0-9a-f]{32}\.service', unit):
        raise InstallerNotStopped('INSTALLER_UNIT_INVALID')
    if status.get('Id') != unit:
        raise InstallerNotStopped('INSTALLER_UNIT_IDENTITY_UNPROVEN')
    if status.get('LoadState') == 'not-found':
        return
    if status.get('Names', unit).split() != [unit]:
        raise InstallerNotStopped('INSTALLER_UNIT_ALIAS_UNREVIEWED')
    group = status.get('ControlGroup', '')
    if group and group != '/system.slice/' + unit:
        raise InstallerNotStopped('INSTALLER_CGROUP_UNREVIEWED')
    if prefix is not None:
        command = status.get('ExecStart', '')
        identity = unit.removesuffix('.service').split('-')[-1]
        if (not re.search(r'--prefix ' + re.escape(str(prefix)) + r'(?=[ ;}]|$)', command)
                or not re.search(r'--job ' + identity + r'(?=[ ;}]|$)', command)):
            raise InstallerNotStopped('INSTALLER_COMMAND_IDENTITY_UNPROVEN')
        script = re.search(r'(/[^ ;{}]+/(?:remote_upgrade|upgrade_subprocess)\.py)(?=[ ;}]|$)', command)
        if script is None or not Path(script[1]).resolve().is_relative_to(Path(prefix)):
            raise InstallerNotStopped('INSTALLER_COMMAND_IDENTITY_UNPROVEN')


def unit_quiescent(unit, status):
    if status.get('ControlGroup', '') not in ('', '/system.slice/' + unit):
        raise InstallerNotStopped('INSTALLER_CGROUP_UNREVIEWED')
    if status.get('LoadState') != 'not-found':
        if status.get('ActiveState') not in ('inactive', 'failed') or status.get('MainPID') != '0':
            return False
        if status.get('ControlPID', '0') != '0':
            return False
    # A dead main PID is insufficient: installer grandchildren may still write.
    root = Path('/sys/fs/cgroup')
    unified = (root / 'cgroup.controllers').is_file()
    if not unified:
        # Kylin installations may use the named systemd v1 hierarchy.
        matches = []
        for line in Path('/proc/self/mountinfo').read_text().splitlines():
            before, _, after = line.partition(' - ')
            fields, mount = after.split(), before.split()
            if len(fields) >= 3 and fields[0] == 'cgroup' and 'name=systemd' in fields[2].split(','):
                matches.append(Path(mount[4]))
        if len(matches) != 1 or '\\' in str(matches[0]):
            raise InstallerNotStopped('INSTALLER_CGROUP_MODE_UNPROVEN')
        root = matches[0]
    group = root / 'system.slice' / unit
    if group.is_symlink():
        raise InstallerNotStopped('INSTALLER_CGROUP_UNREVIEWED')
    if not group.exists():
        return True
    try:
        if not unified:
            paths = [group / 'tasks', *group.glob('**/tasks')]
            return all(path.is_file() and not path.read_text().strip() for path in paths)
        events = dict(line.split() for line in (group / 'cgroup.events').read_text().splitlines())
        return events.get('populated') == '0'
    except (OSError, ValueError):
        raise InstallerNotStopped('INSTALLER_CGROUP_STATUS_UNAVAILABLE') from None


def unit_status(unit):
    result = subprocess.run(['/usr/bin/systemctl', 'show', unit],
                            capture_output=True, text=True, timeout=10)
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode and fields.get('LoadState') != 'not-found':
        raise InstallerNotStopped('INSTALLER_STATUS_UNAVAILABLE')
    return fields


def stop_installer(unit, prefix=None):
    try:
        before = unit_status(unit)
        validate_unit(unit, before, prefix)
        if unit_quiescent(unit, before):
            return
        result = subprocess.run(['/usr/bin/systemctl', 'stop', unit],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
        status = unit_status(unit)
        validate_unit(unit, status, prefix)
        if result.returncode == 0 and unit_quiescent(unit, status):
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise InstallerNotStopped('INSTALLER_STOP_NOT_CONFIRMED')


def run_install(prefix, job_id, python, wrapper, timeout=900, progress=None):
    if not re.fullmatch('[0-9a-f]{32}', job_id):
        raise ValueError('INVALID_UPGRADE_JOB')
    unit = 'xunjia-upgrade-apply-' + job_id + '.service'
    command = ['/usr/bin/systemd-run', '--unit=' + unit, '--property=Type=simple',
               '--property=RemainAfterExit=yes', '--property=Restart=no',
               '--property=KillMode=control-group', '--property=TimeoutStopSec=20',
               '--property=UMask=0077', str(python), '-I', '-B', str(wrapper),
               '--prefix', str(prefix), '--job', job_id]
    try:
        launched = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        if launched.returncode:
            stop_installer(unit, prefix)
            raise ValueError('INSTALLER_START_FAILED')
        deadline = time.monotonic() + timeout
        while True:
            if progress is not None:
                try:progress()
                except Exception:pass  # Diagnostics cannot control the installer.
            status = unit_status(unit)
            if status.get('SubState') in ('exited', 'failed', 'dead') or status.get('ActiveState') in ('inactive', 'failed'):
                code = status.get('ExecMainStatus')
                result = int(code) if code and code.isdigit() else 1
                if status.get('Result') != 'success' or status.get('ExecMainCode') not in ('1', 'exited'):
                    result = result or 1
                stop_installer(unit, prefix)
                return result
            if status.get('LoadState') == 'not-found':
                stop_installer(unit, prefix)
                raise ValueError('INSTALLER_RESULT_MISSING')
            if time.monotonic() >= deadline:
                stop_installer(unit, prefix)
                return 124
            time.sleep(1)
    except InstallerNotStopped:
        raise
    except (OSError, subprocess.TimeoutExpired):
        stop_installer(unit, prefix)
        raise ValueError('INSTALLER_CONTROL_FAILED') from None
