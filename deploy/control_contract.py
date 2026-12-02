"""Read-only compatibility checks for the stable upgrade-control bootstrap.

Installed bootstrap bytes change only when the signed capsule carries an
explicit `control_authorization` naming both the installed and the new digest.
"""
from pathlib import Path
import hashlib
import json

FROZEN = {
    'bootstrap.py': 'control_bootstrap.py',
    'bootstrap_lib/common.py': 'common.py',
    'bootstrap_lib/mount_xunjia.py': 'mount_xunjia.py',
}
# Reviewed bytes of deploy/mount_bootstrap.py, installed as bootstrap_lib/mount_xunjia.py.
MOUNT_SHA256 = '229f7566c7bc1c765df0acd6fc7b8089f7743b185021482a707d2ecab40d02f1'


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def bootstrap_source(bundle, name):
    deploy = Path(bundle) / 'deploy'
    path=deploy/('mount_bootstrap.py' if name=='mount_xunjia.py' else name)
    if path.is_symlink() or path.resolve()!=path.absolute() or not path.is_file():
        raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
    return path


def bootstrap_bytes(bundle, name):
    data = bootstrap_source(bundle, name).read_bytes()
    if name=='mount_xunjia.py' and hashlib.sha256(data).hexdigest()!=MOUNT_SHA256:
        raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
    return data


def authorized(authorization, destination, before, after):
    """True only for an explicitly signed replacement of these exact installed bytes."""
    if not isinstance(authorization, dict):
        return False
    entry = authorization.get('bootstrap', {}).get(destination)
    return (isinstance(entry, dict) and entry.get('to') == after
            and isinstance(entry.get('from'), list) and before in entry['from'])


def check_baseline(source, target, *, authorize=False):
    """An existing control installation must remain compatible before packing.

    With `authorize`, changed bootstrap bytes are returned as the replacement
    to sign into the capsule instead of being rejected.
    """
    source, target = Path(source), Path(target)
    if not (source / 'deploy/install_upgrade_control.py').is_file():
        raise ValueError('INDEPENDENT_UPGRADE_CONTROL_REQUIRED')
    changes = {}
    for destination, name in FROZEN.items():
        old = _digest(bootstrap_source(source,name))
        new = hashlib.sha256(bootstrap_bytes(target,name)).hexdigest()
        if old != new:
            if not authorize:
                raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
            changes[destination] = {'from': old, 'to': new}
    if _digest(source / 'requirements.lock') != _digest(target / 'requirements.lock'):
        raise ValueError('CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED')
    return {'compatible': True, 'existing_control': True, 'changes': changes}


def merge_authorization(changes):
    """Combine per-baseline changes into the capsule's literal authorization."""
    bootstrap = {}
    for change in changes:
        for destination, item in change.items():
            entry = bootstrap.setdefault(destination, {'from': [], 'to': item['to']})
            if entry['to'] != item['to']:
                raise ValueError('CONTROL_BOOTSTRAP_AUTHORIZATION_AMBIGUOUS')
            if item['from'] not in entry['from']:
                entry['from'] = sorted(entry['from'] + [item['from']])
    return {'bootstrap': bootstrap} if bootstrap else None


def check_installed(bundle, prefix, *, authorization=None):
    """Check only existing state; never create a prefix, lock, or journal."""
    bundle, root = Path(bundle), Path(prefix) / 'control'
    if root.is_symlink() or root.exists() and not root.is_dir():
        raise ValueError('CONTROL_PATH_UNSAFE')
    replacements = {}
    for destination, source in FROZEN.items():
        path = root / destination
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        data=bootstrap_bytes(bundle,source)
        if path.exists() and (not path.is_file() or path.read_bytes() != data):
            before, after = _digest(path) if path.is_file() else None, hashlib.sha256(data).hexdigest()
            if not authorized(authorization, destination, before, after):
                raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
            replacements[destination] = {'before': before, 'after': after}
    ready = root / 'venv-ready.json'
    if ready.is_symlink() or ready.exists() and not ready.is_file():
        raise ValueError('CONTROL_PYTHON_SYMLINK')
    if ready.exists():
        saved = json.loads(ready.read_text())
        if saved.get('requirements_sha256') != _digest(bundle / 'requirements.lock'):
            raise ValueError('CONTROL_DEPENDENCIES_CHANGED_REVIEW_REQUIRED')
    return {'compatible': True, 'existing_control': root.exists(), 'bootstrap_replacements': replacements}
