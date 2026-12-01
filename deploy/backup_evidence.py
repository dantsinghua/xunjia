"""Match an external backup job's restore-verification receipt to the SQL target."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import math
import os
import stat
import time


@contextmanager
def _open_file(path):
    if path.absolute() != path.resolve():
        raise ValueError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise ValueError()
        yield source, info


def verified_backup(path, host, port, database):
    """The trusted restore job writes a root-owned adjacent receipt after its test restore."""
    path = Path(path).absolute()
    receipt = path.with_name(path.name + '.restore.json')
    try:
        with _open_file(receipt) as (source, info):
            if info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > 16384:
                raise ValueError()
            proof = json.loads(source.read(16385))
        now = time.time()
        completed, tested = proof['backup_completed_at'], proof['restore_verified_at']
        target = {'host': host, 'port': port, 'database': database}
        tested_target = proof['restored_to']
        if (proof['version'] != 1 or proof['source'] != target or proof['result'] != 'RESTORE_VERIFIED'
                or not all(type(v) in (int, float) and math.isfinite(v) for v in (completed, tested))
                or not 0 < completed <= tested <= now or not isinstance(tested_target, dict)
                or set(tested_target) != set(target) or tested_target == target
                or not all(isinstance(tested_target[k], str) and tested_target[k].strip() for k in ('host','database'))
                or type(tested_target['port']) is not int or not 1 <= tested_target['port'] <= 65535):
            raise ValueError()
        with _open_file(path) as (source, info):
            if type(proof['bytes']) is not int or info.st_size != proof['bytes']:
                raise ValueError()
            hasher = hashlib.sha256()
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                hasher.update(chunk)
            digest = hasher.hexdigest()
            if digest != proof['sha256'] or os.fstat(source.fileno()).st_ctime_ns != info.st_ctime_ns:
                raise ValueError()
        return {'path': str(path), 'sha256': digest, 'bytes': info.st_size, 'source': target,
                'backup_completed_at': completed, 'restore_verified_at': tested, 'restored_to': tested_target}
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise ValueError('BACKUP_RESTORE_PROOF_INVALID') from exc
