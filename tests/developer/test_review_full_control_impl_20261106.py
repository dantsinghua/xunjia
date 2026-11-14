"""Full installation must prepare the persistent controller before success."""
from types import SimpleNamespace
import pytest


def test_control_failure_prevents_full_business_install(tmp_path):
    from deploy.full_install import install_full
    events = []
    manager = SimpleNamespace(preflight=lambda: events.append('preflight'),
                              install=lambda: events.append('business'))
    def fail(_manager):
        events.append('control')
        raise RuntimeError('control failed')
    with pytest.raises(RuntimeError, match='control failed'):
        install_full(manager, control_installer=fail)
    assert events == ['preflight', 'control']


def test_full_result_contains_verified_control_result():
    from deploy.full_install import install_full
    events = []
    manager = SimpleNamespace(preflight=lambda: events.append('preflight'),
        install=lambda: events.append('business') or {'status': 'installed_stopped'})
    result = install_full(manager, control_installer=lambda _: events.append('control') or {'status': 'ready'})
    assert events == ['preflight', 'control', 'business']
    assert result['upgrade_control'] == {'status': 'ready'}


def test_fresh_install_has_control_before_business_start():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[2] / 'deploy/fresh_install.py').read_text()
    assert source.index('prepare_full_control(manager)') < source.index('manager.service.start()')
