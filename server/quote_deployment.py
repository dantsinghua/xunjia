"""Quote writes share the existing deployment gates; no second upgrade ledger."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
from server.upgrade_barrier import safe_path, deployment_blockers


class QuoteDeploymentBusy(ValueError):
    code = 'QUOTE_DEPLOYMENT_BUSY'

    def __init__(self,blockers=None):
        self.blockers=blockers or []
        detail='；'.join((item.get('job_id') or item.get('record') or 'ledger')+': '+item['code'] for item in self.blockers[:8])
        super().__init__('行情配置等待升级或恢复完成，暂不登录、写配置或启动采集'+('；'+detail if detail else ''))


def managed_prefix(directory):
    directory = safe_path(directory)
    if directory.parent.name == 'config':
        return directory.parent.parent
    raw = os.environ.get('XUNJIA_PREFIX', '').strip()
    if raw:
        return safe_path(raw)
    state = os.environ.get('XUNJIA_STATE_DIR', '').strip()
    if state and Path(state).name == 'state':
        return safe_path(state).parent
    return None


def _pending(prefix):
    blockers=deployment_blockers(prefix)
    if blockers:raise QuoteDeploymentBusy(blockers)


@contextmanager
def local_guard(prefix):
    descriptors = []
    try:
        for path in (prefix/'state/upgrade/operation.lock', prefix/'.xunjia-incremental.lock', prefix/'.xunjia-deploy.lock'):
            safe_path(path)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
            descriptors.append(fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077: raise QuoteDeploymentBusy()
            try: fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError: raise QuoteDeploymentBusy() from None
        _pending(prefix)
        yield descriptors
    finally:
        for fd in reversed(descriptors): os.close(fd)

@contextmanager
def deployment_guard(directory):
    prefix=managed_prefix(directory)
    if prefix is None:
        yield
        return
    if os.environ.get('XUNJIA_BUSINESS_SERVICE')=='1':
        from deploy.business_guard import borrow_locks
        with borrow_locks(prefix):
            yield
    else:
        with local_guard(prefix):
            yield
