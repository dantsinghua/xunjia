"""Control compatibility is checked before installation creates mutable state."""
import json
from pathlib import Path

import pytest


def contract():
    from deploy.control_contract import check_installed, check_baseline
    return check_installed, check_baseline


def bundle(path):
    (path / 'deploy').mkdir(parents=True)
    for name in ('control_bootstrap.py', 'common.py', 'mount_bootstrap.py'):
        if name == "mount_bootstrap.py":
            frozen = Path(__file__).resolve().parents[2] / "deploy/mount_bootstrap.py"
            (path / 'deploy' / name).write_bytes(frozen.read_bytes())
        else:
            (path / 'deploy' / name).write_text('frozen-' + name)
    (path / 'requirements.lock').write_text('dependency==1\n')
    (path / 'deploy/install_upgrade_control.py').write_text('present')
    return path


def test_first_control_install_check_does_not_create_prefix(tmp_path):
    check, _ = contract()
    target = bundle(tmp_path / 'bundle'); prefix = tmp_path / 'absent'
    assert check(target, prefix)['compatible']
    assert not prefix.exists()


@pytest.mark.parametrize('name', ['control_bootstrap.py', 'common.py', 'mount_xunjia.py', 'requirements.lock'])
def test_changed_frozen_inputs_rejected_by_builder_and_installed_check(tmp_path, name):
    check, compare = contract()
    old = bundle(tmp_path / 'old'); target = bundle(tmp_path / 'new')
    rel = Path(name) if name == 'requirements.lock' else Path('deploy') / name
    if name=='mount_xunjia.py': rel=Path('deploy/mount_bootstrap.py')
    (target / rel).write_text('changed')
    with pytest.raises(ValueError, match='CONTROL_.*CHANGED_REVIEW_REQUIRED'):
        compare(old, target)
    root = tmp_path / 'site/control'; root.mkdir(parents=True)
    import hashlib
    if name == 'requirements.lock':
        (root / 'venv-ready.json').write_text(json.dumps({'requirements_sha256': hashlib.sha256((old / rel).read_bytes()).hexdigest()}))
    else:
        dst = root / {'control_bootstrap.py': 'bootstrap.py', 'common.py': 'bootstrap_lib/common.py', 'mount_xunjia.py': 'bootstrap_lib/mount_xunjia.py'}[name]
        dst.parent.mkdir(exist_ok=True); dst.write_bytes((old / rel).read_bytes())
    with pytest.raises(ValueError, match='CONTROL_.*CHANGED_REVIEW_REQUIRED'):
        check(target, root.parent)


def test_ordinary_business_change_does_not_require_control_migration(tmp_path):
    _, compare = contract()
    old = bundle(tmp_path / 'old'); target = bundle(tmp_path / 'new')
    (target / 'business.py').write_text('new business behavior')
    assert compare(old, target)['compatible']
