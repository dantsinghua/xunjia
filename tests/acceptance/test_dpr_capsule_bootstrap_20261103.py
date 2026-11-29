"""Root diff-review gates: frozen bootstrap bytes and truly standalone failures."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from deploy import build_incremental as builder
from deploy import install_upgrade_control as installer
from tests.release.test_incremental_capsule import sample
from tests.release.test_deployment_contract import manifest, write
from tests.acceptance.test_upgrade_control_remediation_20261102 import control_bundle, BUILD
from tests.acceptance.test_remote_upgrade_20261030 import signing


ROOT = Path(__file__).resolve().parents[2]
# Candidate2's independently verified bootstrap protocol, not a release approval.
# DPR changes business/runtime code only; changing these bytes needs a new protocol decision.
FROZEN = {
    'control_bootstrap.py': 'e565755f04ae13df130efae0b83b9cdfdbf0476d720990bbcf5006b0e3374c1e',
    'common.py': '549c94a79a24e80320bbf8edeedc1a61219c091769baa474fce63d255aa6f6fe',
    'mount_xunjia.py': 'e4a33ec8c97c516b789529543b20a7b0098bae8cd9c5ccd06eec43678a10e9a3',
}


@pytest.mark.parametrize('name', FROZEN)
def test_dpr_frozen_bootstrap_inputs_keep_verified_candidate2_bytes(name):
    assert hashlib.sha256((ROOT / 'deploy' / name).read_bytes()).hexdigest() == FROZEN[name], name


@pytest.mark.parametrize('previous', ['installed-ready', 'rolled-back-residue'])
def test_dpr_ready_control_allows_new_ordinary_build_without_replacing_bootstrap(control_bundle, monkeypatch, previous):
    case = control_bundle
    root, old_runtime = installer.prepare_runtime(case.source, case.prefix, BUILD)
    for destination, source in {'bootstrap.py': 'control_bootstrap.py',
            'bootstrap_lib/common.py': 'common.py', 'bootstrap_lib/mount_xunjia.py': 'mount_xunjia.py'}.items():
        data = (case.source / 'deploy' / source).read_bytes()
        assert hashlib.sha256(data).hexdigest() == FROZEN[source]
        target = root / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o600)
    (root / 'current').symlink_to(old_runtime)
    metadata = {'build_id': BUILD, 'prefix': str(case.prefix), 'unit': installer.UNIT}
    (root / 'installed.json').write_text(json.dumps(metadata))
    write(case.units / installer.UNIT, installer.unit_text(case.prefix).decode())
    if previous == 'rolled-back-residue':
        (root / 'activation.json').write_text(json.dumps({'phase': 'ROLLED_BACK'}))
    frozen = {name: (root / name).read_bytes() for name in
              ('bootstrap.py', 'bootstrap_lib/common.py', 'bootstrap_lib/mount_xunjia.py', 'venv-ready.json')}
    old_payload = {str(path.relative_to(old_runtime)): path.read_bytes()
                   for path in old_runtime.rglob('*') if path.is_file()}
    next_source = case.source.parent / 'next-business-build'
    shutil.copytree(case.source, next_source)
    version = json.loads((next_source / 'VERSION.json').read_text())
    version['build_id'] = 'c' * 64
    (next_source / 'VERSION.json').write_text(json.dumps(version))
    (next_source / 'app/server/app.py').write_text('# new ordinary business build; never imported\n')
    manifest(next_source)
    import upgrade_supervisor
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', lambda unit: {
        'Id': unit, 'LoadState': 'loaded', 'FragmentPath': str(case.units / unit),
        'ActiveState': 'active', 'UnitFileState': 'enabled'})
    reached = []
    def activation_boundary(bundle, prefix, control, runtime, build, config_dir, unit_dir):
        reached.append(build)
        return {'status': 'preactivation-verified', 'build_id': build}
    monkeypatch.setattr(installer, 'activate', activation_boundary)
    result = installer.install(next_source, case.prefix, config_dir=case.nginx, unit_dir=case.units)
    assert result == {'status': 'preactivation-verified', 'build_id': 'c' * 64}
    assert reached == ['c' * 64]
    assert (root / 'current').resolve() == old_runtime
    assert {name: (root / name).read_bytes() for name in frozen} == frozen
    assert {str(path.relative_to(old_runtime)): path.read_bytes()
            for path in old_runtime.rglob('*') if path.is_file()} == old_payload


@pytest.mark.parametrize('failure,expected_code,expected_type', [
    ('missing-install', 'INSTALLED_BUILD_UNPROVEN', 'ValueError'),
    ('missing-baseline', 'NO_INTACT_SUPPORTED_BASE_BUNDLE', 'ValueError'),
    ('missing-explicit-bundle', 'INCREMENTAL_FAILED_FILENOTFOUNDERROR', 'FileNotFoundError'),
])
def test_dpr_capsule_reports_early_failure_without_any_repository_imports(tmp_path, failure, expected_code, expected_type):
    old = sample(tmp_path / 'synthetic-old', 'a' * 64, '# synthetic old\n')
    new = sample(tmp_path / 'synthetic-new', 'b' * 64, '# synthetic new\n')
    stage = tmp_path / 'empty-stage'
    stage.mkdir()
    capsule = stage / 'upgrade.py'
    generated = tmp_path / 'synthetic-upgrade.py'
    builder.build([old], new, generated)
    shutil.copyfile(generated, capsule)
    # Restrict discovery to this empty test stage; execute all capsule logic,
    # imports and the real top-level failure handler unchanged.
    source = capsule.read_text()
    assert source.count("DISCOVERY_ROOTS = (Path('/home'), Path('/root'))") == 1
    capsule.write_text(source.replace("DISCOVERY_ROOTS = (Path('/home'), Path('/root'))",
                                      'DISCOVERY_ROOTS = (Path(__file__).absolute().parent,)'))
    prefix = tmp_path / 'site'
    args = ['--check', '--prefix', str(prefix)]
    if failure == 'missing-baseline':
        write(prefix / 'app/VERSION.json', json.dumps({'build_id': 'a' * 64}))
    elif failure == 'missing-explicit-bundle':
        args.extend(['--bundle', str(tmp_path / 'SECRET_PATH_MUST_NOT_APPEAR')])
    environment = {'PATH': os.defpath, 'LANG': 'C.UTF-8'}
    isolation = subprocess.run([sys.executable, '-I', '-B', '-c',
        'import importlib.util;assert importlib.util.find_spec("common") is None;'
        'assert importlib.util.find_spec("deploy") is None'], cwd=stage, env=environment,
        capture_output=True, text=True, timeout=15)
    assert isolation.returncode == 0, isolation.stderr
    result = subprocess.run([sys.executable, '-I', '-B', str(capsule), *args], cwd=stage,
                            env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 2, result.stdout + result.stderr
    assert 'Traceback' not in result.stderr and 'ModuleNotFoundError' not in result.stderr
    assert 'SECRET_PATH_MUST_NOT_APPEAR' not in result.stderr + result.stdout
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 2, result.stderr
    assert json.loads(lines[0]) == {'code': expected_code, 'error_type': expected_type, 'phase': 'preflight'}
    assert lines[1] == expected_code
    assert sorted(path.name for path in stage.iterdir()) == ['upgrade.py']
