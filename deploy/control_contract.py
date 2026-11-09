"""Read-only compatibility checks for the stable upgrade-control bootstrap."""
from pathlib import Path
import hashlib
import json

FROZEN = {
    'bootstrap.py': 'control_bootstrap.py',
    'bootstrap_lib/common.py': 'common.py',
    'bootstrap_lib/mount_xunjia.py': 'mount_xunjia.py',
}


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_baseline(source, target):
    """An existing control installation must remain compatible before packing."""
    source, target = Path(source), Path(target)
    if not (source / 'deploy/install_upgrade_control.py').is_file():
        return {'compatible': True, 'existing_control': False}
    for name in FROZEN.values():
        old, new = source / 'deploy' / name, target / 'deploy' / name
        if not old.is_file() or not new.is_file() or _digest(old) != _digest(new):
            raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
    if _digest(source / 'requirements.lock') != _digest(target / 'requirements.lock'):
        raise ValueError('CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED')
    return {'compatible': True, 'existing_control': True}


def check_installed(bundle, prefix):
    """Check only existing state; never create a prefix, lock, or journal."""
    bundle, root = Path(bundle), Path(prefix) / 'control'
    if root.is_symlink() or root.exists() and not root.is_dir():
        raise ValueError('CONTROL_PATH_UNSAFE')
    for destination, source in FROZEN.items():
        path = root / destination
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        if path.exists() and (not path.is_file() or path.read_bytes() != (bundle / 'deploy' / source).read_bytes()):
            raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
    ready = root / 'venv-ready.json'
    if ready.is_symlink() or ready.exists() and not ready.is_file():
        raise ValueError('CONTROL_PYTHON_SYMLINK')
    if ready.exists():
        saved = json.loads(ready.read_text())
        if saved.get('requirements_sha256') != _digest(bundle / 'requirements.lock'):
            raise ValueError('CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED')
    return {'compatible': True, 'existing_control': root.exists()}
