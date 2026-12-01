"""业务服务和独立升级控制器共用的原子配置写入。调用方决定暂存目录和持久化边界。"""
from contextlib import contextmanager
import json
import os
import stat
import tempfile
from pathlib import Path


def institution_config_path(explicit, state_dir):
    """Service, worker and log delivery use the same institution connection."""
    explicit, state_dir = explicit.strip(), state_dir.strip()
    if not explicit and not state_dir:
        raise ValueError('INSTITUTION_CONFIG_PATH_MISSING')
    path = Path(explicit) if explicit else Path(state_dir) / 'institution-connection.json'
    if not path.is_absolute():
        raise ValueError('INSTITUTION_CONFIG_PATH_NOT_ABSOLUTE')
    return path


def read_private_json(path, *, limit, unsafe, flags=0):
    """先核对打开的文件描述符再解析。调用方保留各自的大小上限和公开错误。"""
    if path.resolve() != path.absolute():
        raise unsafe
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | flags)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > limit:
            raise unsafe
        return json.loads(stream.read(limit + 1))


@contextmanager
def config_write_lock(path):
    """锁覆盖读取旧版本、比较修订号及发布文件。"""
    import fcntl
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def sync_directory(directory, *, nofollow=False):
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    fd = os.open(directory, flags | os.O_NOFOLLOW if nofollow else flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def atomic_stream(path, *, directory=None, prefix=None, mode=0o600, sync_parent=False,
                  nofollow_parent=False, stream_mode='wb', encoding=None):
    """只有序列化、flush 和 fsync 全部成功才替换目标。文本调用方可以直接流式写入。"""
    fd, temporary = tempfile.mkstemp(prefix=prefix or '.' + path.name + '-', dir=directory or path.parent)
    try:
        with os.fdopen(fd, stream_mode, encoding=encoding) as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
        if sync_parent:
            sync_directory(path.parent, nofollow=nofollow_parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_write(path, data, *, directory=None, prefix=None, mode=0o600, sync_parent=False):
    with atomic_stream(path, directory=directory, prefix=prefix, mode=mode, sync_parent=sync_parent) as stream:
        stream.write(data)
