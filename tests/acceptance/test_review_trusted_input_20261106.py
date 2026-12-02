"""Trusted input boundary before importing installer code or touching services."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from tests.release.test_incremental_capsule import case, installed, FakeManager


@pytest.mark.parametrize('writable', ['bundle-root', 'import-directory', 'import-source'])
def test_mutable_untrusted_bundle_is_rejected_before_deployment_imports(case, writable):
    bundle, prefix, nginx = installed(case)
    target = {'bundle-root': bundle, 'import-directory': bundle / 'deploy',
              'import-source': bundle / 'deploy/start.sh'}[writable]
    target.chmod(0o777 if target.is_dir() else 0o666)
    manager = FakeManager(bundle, prefix)
    before = {path: path.read_bytes() for path in prefix.rglob('*') if path.is_file()}
    with pytest.raises((ValueError, RuntimeError), match='(?i)(unsafe|permission|writ|trust|owner)'):
        case.module.deploy(bundle, prefix, apply=False, manager_factory=lambda *_: manager,
                           nginx_config=nginx)
    assert manager.calls == [], 'Reject attacker-writable input before even importing its Manager'
    assert all(path.read_bytes() == data for path, data in before.items())


@pytest.mark.parametrize('migration', ['automatic_reply_migration', 'automatic_qa_history_migration',
                                      'automatic_physical_index_migration'])
def test_missing_migration_driver_is_rejected_before_any_deployment_preflight(case, monkeypatch, migration):
    bundle, prefix, nginx = installed(case)
    case.module.CAPSULE[migration] = True
    original_import = case.module.importlib.import_module
    def unavailable(name, *args, **kwargs):
        if name == 'pymysql':
            raise ModuleNotFoundError('synthetic pymysql unavailable')
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(case.module.importlib, 'import_module', unavailable)
    manager = FakeManager(bundle, prefix)
    with pytest.raises(ValueError, match='UPGRADE_PYMYSQL_REQUIRED'):
        case.module.deploy(bundle, prefix, apply=True, manager_factory=lambda *_: manager,
                           nginx_config=nginx)
    assert manager.calls == []


@pytest.mark.parametrize('fault', ['old-python', 'missing-pymysql', 'unsafe-bundle'])
def test_unsupervised_job_rejects_unqualified_apply_before_operations(case, monkeypatch, fault):
    bundle, prefix, _ = installed(case)
    module = case.module
    module.CAPSULE['automatic_physical_index_migration'] = fault != 'unsafe-bundle'
    job = 'e' * 32
    monkeypatch.setattr(module, '__file__', str(prefix / 'state/upgrade/jobs' / job / 'upgrade.py'))
    monkeypatch.setattr(module, 'prepare_automatic', lambda _: bundle)
    monkeypatch.setattr(sys, 'argv', ['upgrade.py', '--apply', '--prefix', str(prefix)])
    monkeypatch.setattr(module, 'sys', SimpleNamespace(
        version_info=(3, 11) if fault == 'old-python' else (3, 12),
        argv=['upgrade.py', '--apply', '--prefix', str(prefix)],
        path=list(sys.path), executable=sys.executable, modules=sys.modules))
    monkeypatch.setattr(module, 'os', SimpleNamespace(umask=lambda _: None, geteuid=lambda: 0, environ={}))
    calls = []
    monkeypatch.setitem(sys.modules, 'upgrade_monitor', SimpleNamespace(
        arm=lambda *args: calls.append('monitor-armed')))
    (bundle / 'deploy/upgrade_log_return.py').write_text('# synthetic presence marker\n')
    monkeypatch.setitem(sys.modules, 'upgrade_log_return', SimpleNamespace(
        arm=lambda *args: calls.append('log-return-armed')))
    if fault == 'missing-pymysql':
        original_import = module.importlib.import_module
        def unavailable(name, *args, **kwargs):
            if name == 'pymysql':
                raise ModuleNotFoundError('synthetic missing driver')
            return original_import(name, *args, **kwargs)
        monkeypatch.setattr(module.importlib, 'import_module', unavailable)
    if fault == 'unsafe-bundle':
        bundle.chmod(0o777)
    expected = {'old-python': 'UPGRADE_EXECUTION_PYTHON312_REQUIRED',
                'missing-pymysql': 'UPGRADE_PYMYSQL_REQUIRED',
                'unsafe-bundle': 'SUPERVISED_INSTALLER_REQUIRED'}[fault]
    with pytest.raises(ValueError, match=expected):
        module.main()
    assert calls == [], 'Entry must reject the interpreter/dependency before starting either supervisor'
