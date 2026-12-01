"""Independent late integration gates; no real system services or business DB."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import urllib.error

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('code,typed', [
    ('PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION', True),
    ('PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST', True),
    ('PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION', False),
    ('PASSWORD=synthetic-secret-must-not-leak', False),
])
def test_real_capsule_top_level_preserves_only_typed_public_index_codes(tmp_path, code, typed):
    source = (ROOT / 'deploy/incremental.py').read_text()
    boundary = source.rindex("if __name__ == '__main__':")
    # Preserve the actual product top-level error boundary byte-for-byte.
    # Only replace the task body with a controlled migration failure.
    inject = ("\ndef main():\n"
              f"    sys.path.insert(0, {str(ROOT)!r})\n"
              "    from deploy import physical_thread_migration as migration\n"
              f"    error = getattr(migration, 'MigrationError', ValueError) if {typed!r} else ValueError\n"
              f"    raise error({code!r})\n")
    script = tmp_path / 'capsule.py'
    script.write_text(source[:boundary] + inject + source[boundary:])
    result = subprocess.run([sys.executable, '-I', '-B', str(script), '--check'],
                            cwd=tmp_path, text=True, capture_output=True, timeout=15)
    expected = code if typed else 'INCREMENTAL_FAILED_VALUEERROR'
    assert result.returncode == 2
    assert result.stdout == ''
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 2, result.stderr
    assert json.loads(lines[0]) == {'code': expected, 'error_type': 'ValueError', 'phase': 'preflight'}
    assert lines[1] == expected
    assert 'synthetic-secret-must-not-leak' not in result.stderr and 'Traceback' not in result.stderr


@pytest.mark.parametrize('http_code', [404, 502])
@pytest.mark.parametrize('running', [False, True])
def test_control_mount_distinguishes_stopped_full_install_from_running_upgrade(tmp_path, monkeypatch, http_code, running):
    monkeypatch.syspath_prepend(str(ROOT / 'deploy'))
    import full_install
    import install_upgrade_control as installer
    prefix = tmp_path / 'site'
    bundle = tmp_path / 'bundle'
    root = prefix / 'control'
    build = 'b' * 64
    runtime = root / 'releases' / build
    (runtime / 'deploy').mkdir(parents=True)
    (runtime / 'deploy/upgrade-recovery.html').write_bytes(b'synthetic-recovery-page')
    (bundle / 'deploy').mkdir(parents=True)
    (bundle / 'deploy/install_upgrade_control.py').write_text('# synthetic input marker\n')
    for name in ('nginx-xunjia-map.conf', 'nginx-xunjia-locations.conf', 'nginx-xunjia-locations.legacy.conf'):
        (bundle / 'deploy' / name).write_bytes((ROOT / 'deploy' / name).read_bytes())
    units = tmp_path / 'units'
    units.mkdir()
    nginx = tmp_path / 'nginx'
    (nginx / 'conf.d').mkdir(parents=True)
    (nginx / 'nginx.conf').write_text(f'events {{}}\nhttp {{\n include {nginx}/conf.d/*.conf;\n}}\n')
    (nginx / 'conf.d/njcb.conf').write_text('server {\n listen 80;\n'
        f' include {nginx}/xunjia-locations.conf;\n'
        ' location /api/ { proxy_pass http://127.0.0.1:8000; }\n}\n')
    (nginx / 'xunjia-locations.conf').write_bytes((ROOT / 'deploy/nginx-xunjia-locations.legacy.conf').read_bytes())
    mounted, requests = [], []
    def systemctl(argv, **kwargs):
        if argv[1] == 'show':
            return '\n'.join((f'Id={installer.UNIT}', f'FragmentPath={units / installer.UNIT}',
                'ActiveState=active', 'MainPID=123', f'ExecStart={root / "bootstrap.py"}'))
        return ''
    monkeypatch.setattr(installer, 'run', systemctl)
    monkeypatch.setattr(installer, 'probe', lambda *args: None)
    monkeypatch.setattr(installer, 'owns_listener', lambda *args: True)
    monkeypatch.setattr(installer.mount_xunjia, 'running_nginx', lambda *args: Path('/synthetic/nginx'))
    def http(path, host):
        requests.append(path)
        if path == '/':
            return 200, b'unchanged-neighbor-site'
        if path == '/xunjia/':
            raise urllib.error.HTTPError(path, http_code, 'synthetic old business unavailable', {}, None)
        if path == '/xunjia/upgrade-recovery':
            assert mounted
            return 200, b'synthetic-recovery-page'
        raise AssertionError(path)
    monkeypatch.setattr(installer.mount_xunjia, 'http_read', http)
    def mount(config, source, backup, operation, check, **kwargs):
        check('before')
        mounted.append(True)
        check('after')
        return {'status': 'synthetic-mounted'}
    monkeypatch.setattr(installer.mount_xunjia, 'apply', mount)
    import upgrade_supervisor
    def business_status(unit):
        assert unit == 'xunjia-agent.service'
        script = str(prefix / 'app/deploy/start.sh')
        return {'Id': unit, 'Names': unit, 'LoadState': 'loaded', 'DropInPaths': '',
            'ActiveState': 'active' if running else 'inactive', 'MainPID': '456' if running else '0',
            'ControlPID': '0', 'ExecStart': '{ path=' + script + ' ; argv[]=' + script + ' ; }'}
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', business_status)
    monkeypatch.setattr(upgrade_supervisor, 'unit_quiescent',
                        lambda unit, state: state['MainPID'] == '0' and state['ControlPID'] == '0')
    def install(source, destination, **kwargs):
        return installer.activate(source, destination, root, runtime, build, nginx, units, **kwargs)
    monkeypatch.setattr(installer, 'install', install)
    manager = SimpleNamespace(bundle=bundle, prefix=prefix,
                              service=SimpleNamespace(name='xunjia-agent.service', active=lambda: running))
    if running:
        with pytest.raises((urllib.error.HTTPError, ValueError, installer.DeployError)):
            full_install.prepare_full_control(manager)
        assert mounted == [], 'Running upgrades must not silently waive the business entry guard'
    else:
        result = full_install.prepare_full_control(manager)
        assert result['status'] == 'CONTROL_READY' and mounted == [True]
        assert requests.count('/') >= 2 and '/xunjia/upgrade-recovery' in requests


@pytest.mark.parametrize('trusted', [False, True])
def test_fresh_active_control_is_admitted_and_quiesced_before_prefix_or_database_mutation(tmp_path, monkeypatch, trusted):
    from tests.developer.test_fresh_install_impl import fixture, apply as fresh_apply
    fresh, manager, _ = fixture(tmp_path, monkeypatch)
    import install_upgrade_control as installer
    import upgrade_supervisor
    root = manager.prefix / 'control'
    old = root / 'releases' / ('a' * 64)
    old.mkdir(parents=True)
    (old / 'daemon-marker').write_text('retained original controller')
    (old / 'deploy').mkdir()
    (old / 'deploy/upgrade_daemon.py').write_bytes((ROOT / 'deploy/upgrade_daemon.py').read_bytes())
    (root / 'bootstrap.py').write_bytes((ROOT / 'deploy/control_bootstrap.py').read_bytes())
    (old / 'VERSION.json').write_text(json.dumps({'build_id': 'a' * 64}))
    (root / 'current').symlink_to(old)
    metadata = {'build_id': 'a' * 64, 'prefix': str(manager.prefix), 'unit': installer.UNIT}
    if trusted:
        (root / 'installed.json').write_text(json.dumps(metadata))
    units = tmp_path / 'units'
    units.mkdir()
    (units / installer.UNIT).write_bytes(installer.unit_text(manager.prefix))
    active, database_steps, control_actions = [True], [], []
    def status(unit):
        assert unit == installer.UNIT
        executable = str(root / 'venv/bin/python')
        command = executable + ' -I -B ' + str(root / 'bootstrap.py') + ' --prefix ' + str(manager.prefix)
        return {'Id': unit, 'LoadState': 'loaded', 'FragmentPath': str(units / unit),
            'ActiveState': 'active' if active[0] else 'inactive', 'MainPID': '123' if active[0] else '0',
            'ControlPID': '0', 'UnitFileState': 'enabled', 'Names': unit, 'DropInPaths': '',
            'ExecStart': '{ path=' + executable + ' ; argv[]=' + command + ' ; ignore_errors=no ; }'}
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', status)
    monkeypatch.setattr(upgrade_supervisor, 'unit_quiescent', lambda unit, value: not active[0])
    def systemctl(argv, **kwargs):
        action = argv[1]
        control_actions.append(action)
        if action == 'stop':
            active[0] = False
            manager.events.append('control-stop')
        elif action in ('start', 'restart'):
            active[0] = True
        if action == 'show':
            return '\n'.join(key + '=' + value for key, value in status(installer.UNIT).items())
        return ''
    monkeypatch.setattr(installer, 'run', systemctl)
    monkeypatch.setattr(installer, 'probe', lambda *args: None)
    def database_step(current, evidence, apply, consent=None):
        database_steps.append(apply)
        assert not active[0] and 'stop' in control_actions, 'The old controller must be proven stopped before DB access'
        isolated = list(tmp_path.glob('.xunjia-old-*'))
        assert len(isolated) == 1, 'Old recovery material must remain retained until fresh completion'
        retained = isolated[0] / 'control'
        assert json.loads((retained / 'installed.json').read_text()) == metadata
        assert (retained / 'releases' / ('a' * 64) / 'daemon-marker').read_text() == 'retained original controller'
    monkeypatch.setattr(fresh, 'database_step', database_step)
    def install_control(bundle, prefix, **kwargs):
        assert not active[0], 'Old active controller cannot be reclassified as a new install'
        active[0] = True
        return {'status': 'CONTROL_READY'}
    monkeypatch.setattr(installer, 'install', install_control)
    if not trusted:
        with pytest.raises((ValueError, fresh.DeployError)):
            fresh_apply(fresh, manager, control_unit_dir=units)
        assert database_steps == [], 'Unproven active control must fail before either database preflight or DDL'
        assert (old / 'daemon-marker').read_text() == 'retained original controller'
    else:
        result = fresh_apply(fresh, manager, control_unit_dir=units)
        assert result['status'] == 'fresh_running_verified'
        assert database_steps == [False, True]
        assert active[0] and manager.service.active()
        assert manager.events.index('control-stop') < manager.events.index('stop') < manager.events.index('install')
