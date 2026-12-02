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
from deploy.control_contract import bootstrap_source
from tests.release.test_incremental_capsule import sample
from tests.release.test_deployment_contract import manifest, write
from tests.acceptance.test_upgrade_control_remediation_20261102 import control_bundle, BUILD
from tests.acceptance.test_remote_upgrade_20261030 import signing


ROOT = Path(__file__).resolve().parents[2]
# Candidate2's independently verified bootstrap protocol, not a release approval.
# DPR changes business/runtime code only; changing these bytes needs a new protocol decision.
# 2026-11-30 protocol decision: bootstrap restart backoff/corrupt-journal handling and the
# frozen mount helper without its unreachable CLI. Sites move from the previous bytes
# (control_bootstrap e565755f…, mount e4a33ec8…) only through a signed control_authorization.
FROZEN = {
    'control_bootstrap.py': '04f89cda4cd9dc29db7e61d3aa894f29afbc0d45a4d4a73aebbd10992429b3f5',
    'common.py': '549c94a79a24e80320bbf8edeedc1a61219c091769baa474fce63d255aa6f6fe',
    'mount_xunjia.py': '5af48382a9a5958bb38b99a18aa79486b31a5053d984003e3258f8a2fc70ef67',
}
# Captured from the separately exercised post-power-loss supervisor release.
CURRENT_FROZEN = {**FROZEN, 'control_bootstrap.py': '678c8a80e190ac4a572d00e3c4b11dda35805c90a4bacc3dc30351511c551637'}
CURRENT_FROZEN['mount_xunjia.py']='229f7566c7bc1c765df0acd6fc7b8089f7743b185021482a707d2ecab40d02f1'


@pytest.mark.parametrize('name', CURRENT_FROZEN)
def test_dpr_frozen_bootstrap_inputs_keep_verified_candidate2_bytes(name):
    assert hashlib.sha256(bootstrap_source(ROOT, name).read_bytes()).hexdigest() == CURRENT_FROZEN[name], name


@pytest.mark.parametrize('previous', ['installed-ready', 'rolled-back-residue'])
def test_dpr_ready_control_allows_new_ordinary_build_without_replacing_bootstrap(control_bundle, monkeypatch, previous):
    case = control_bundle
    root, old_runtime = installer.prepare_runtime(case.source, case.prefix, BUILD)
    for destination, source in {'bootstrap.py': 'control_bootstrap.py',
            'bootstrap_lib/common.py': 'common.py', 'bootstrap_lib/mount_xunjia.py': 'mount_xunjia.py'}.items():
        data = bootstrap_source(case.source, source).read_bytes()
        assert hashlib.sha256(data).hexdigest() == CURRENT_FROZEN[source]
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

def test_previous_signed_supervisor_requires_explicit_transition():
    from deploy.control_contract import authorized
    previous = FROZEN['control_bootstrap.py']
    target = CURRENT_FROZEN['control_bootstrap.py']
    assert previous != target
    entry = {'bootstrap': {'bootstrap.py': {'from': [previous], 'to': target}}}
    assert not authorized(None, 'bootstrap.py', previous, target)
    assert not authorized(entry, 'bootstrap.py', '0'*64, target)
    assert not authorized(entry, 'bootstrap.py', previous, '0'*64)
    assert authorized(entry, 'bootstrap.py', previous, target)
