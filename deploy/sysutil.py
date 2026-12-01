"""Shared, standard-library deployment primitives for the non-frozen modules.

Frozen bootstrap files (common.py, control_bootstrap.py, mount_bootstrap.py)
and self-contained entrypoints (incremental capsule, bootstrap_runtime.py,
upgrade_bootstrap.py) must not import this module.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import shutil

DATABASE = 'xunjia_business'


@contextmanager
def exclusive_lock(path, busy=None, *, nofollow=True, verify=None):
    """Non-blocking exclusive flock on a 0600 file, released by closing it.

    `verify(fd)` runs before locking; `busy()` builds the error raised while
    another process holds the lock (default: the original BlockingIOError).
    """
    fd = os.open(path, os.O_CREAT | os.O_RDWR | (os.O_NOFOLLOW if nofollow else 0), 0o600)
    try:
        if verify is not None:
            verify(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if busy is None:
                raise
            raise busy() from None
        yield fd
    finally:
        os.close(fd)


class DiskSpaceError(OSError):
    pass


def parse_properties(text):
    """Parse `systemctl show` KEY=VALUE output; later duplicates win like systemd."""
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


_DIGESTS = {}


def file_digest(path):
    """SHA-256 of a regular file, reused while (device, inode, mtime, size) is unchanged."""
    path = Path(path)
    info = path.stat()
    key = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    cached = _DIGESTS.get(key)
    if cached is not None:
        return cached
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(part)
    after = path.stat()
    digest = value.hexdigest()
    if (after.st_ino, after.st_mtime_ns, after.st_size) == (info.st_ino, info.st_mtime_ns, info.st_size):
        _DIGESTS[key] = digest
    return digest


def tree_signature(root):
    """Cheap identity of a tree: every entry's (path, inode, mode, size, mtime)."""
    root = Path(root)
    rows = []
    for directory, folders, names in os.walk(root):
        folders.sort()
        for name in sorted(folders + names):
            path = Path(directory) / name
            info = path.lstat()
            rows.append((str(path.relative_to(root)), info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns))
    return hashlib.sha256(repr(rows).encode()).hexdigest()


_VERIFIED = {}


def verified_once(root, verify):
    """Run a full-content verifier once per unchanged tree within this process."""
    key = (str(Path(root).absolute()), tree_signature(root))
    if key not in _VERIFIED:
        _VERIFIED[key] = verify(root)
    return dict(_VERIFIED[key])


def tree_bytes(root):
    total = 0
    for directory, _, names in os.walk(root):
        for name in names:
            path = Path(directory) / name
            if not path.is_symlink():
                total += path.stat().st_size
    return total


def require_free_space(target, required, *, margin=256 * 1024 * 1024, code='INSUFFICIENT_DISK_SPACE'):
    """Fail before staging when the target filesystem cannot hold `required` bytes plus margin."""
    target = Path(target)
    probe = target
    while not probe.exists():
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < required + margin:
        raise DiskSpaceError(code)
    return {'required': required + margin, 'free': free}
