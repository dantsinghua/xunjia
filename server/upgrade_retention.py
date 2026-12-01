"""Thirty-day cleanup of explicitly registered downloads, never arbitrary paths."""
from __future__ import annotations
from contextlib import ExitStack, contextmanager
import ctypes
import fcntl
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import stat
import time

SECONDS = 30 * 86400
QUARANTINE_NAME = re.compile(r'fresh-[0-9]{8}-[0-9]{6}-[A-Za-z0-9_]+')


def quarantine_record(path):
    """A fresh-install quarantine is ours only with its adjacent installer record."""
    record = path.with_name(path.name + '.json')
    try:
        if record.is_symlink() or not record.is_file() or record.stat().st_size > 65536:
            return None
        value = json.loads(record.read_text(encoding='utf8'))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get('kind') != 'fresh-install-old-prefix' or value.get('path') != str(path):
        return None
    return value


def _check_deadline(deadline):
    if deadline is not None and time.monotonic()>=deadline:
        raise TimeoutError('RETENTION_SCAN_BUDGET')


def fingerprint(path, deadline=None):
    """Inventory metadata without following links or reading private contents."""
    path = Path(path)
    digest = hashlib.sha256()
    newest = 0
    stack = [path]
    while stack:
        _check_deadline(deadline)
        item = stack.pop()
        s = item.lstat()
        if not (stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode) or stat.S_ISLNK(s.st_mode)):
            raise ValueError('RETENTION_SPECIAL_FILE')
        newest = max(newest, s.st_mtime)
        row = [str(item.relative_to(path)), s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns]
        if item.is_symlink():
            row.append(os.readlink(item))
        digest.update(json.dumps(row).encode())
        if stat.S_ISDIR(s.st_mode):
            children = []
            for child in item.iterdir():
                _check_deadline(deadline)
                children.append(child)
            stack.extend(sorted(children, reverse=True))
    return digest.hexdigest(), newest


def register_artifact(store, path, kind, *, deadline=None):
    path = Path(path).absolute()
    if path.is_symlink() or path.resolve() != path or not path.exists():
        raise ValueError('RETENTION_PATH_INVALID')
    if kind not in ('job', 'bundle', 'release', 'partial', 'quarantine'):
        raise ValueError('RETENTION_KIND_INVALID')
    digest, stamp = fingerprint(path,deadline)
    with store.db() as db:
        db.execute('''INSERT INTO artifact(path,kind,created_at,fingerprint) VALUES(?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET kind=excluded.kind,
              created_at=CASE WHEN artifact.fingerprint=excluded.fingerprint THEN artifact.created_at ELSE excluded.created_at END,
              fingerprint=excluded.fingerprint,removed_at=NULL''',
                   (str(path), kind, stamp, digest))


def _in_namespace(path, kind, store, prefix):
    # Only products this system registered inside PREFIX; operator files elsewhere are never candidates.
    if kind == 'job':
        return path.parent == store.root / 'jobs' and len(path.name) == 32 and all(c in '0123456789abcdef' for c in path.name)
    if kind == 'bundle':
        return (path.parent == store.root / 'bundles'
                and (path.name.startswith(('xunjia-update-', 'xunjia-agent-batch1-')) or path.name == 'update-ready'))
    if kind == 'partial':
        return (path.parent == store.root / 'bundles'
                and re.fullmatch(r'\.xunjia-incremental-[A-Za-z0-9_-]+', path.name) is not None)
    if kind == 'release':
        return path.parent == prefix / 'releases' and not path.name.startswith('.xunjia-retired-')
    if kind == 'quarantine':
        return (path.parent == prefix / 'state/quarantine' and QUARANTINE_NAME.fullmatch(path.name) is not None
                and quarantine_record(path) is not None)
    return False


def allowed(path,kind,store,prefix):
    return (not path.is_symlink() and path.resolve()==path and _in_namespace(path,kind,store,prefix)
            and (kind!='release' or (path/'RELEASE.json').is_file())
            and (kind!='quarantine' or path.is_dir()))

def _discoverable(store, prefix):
    yield from ((p,'release') for p in (prefix/'releases').glob('*') if (p/'RELEASE.json').is_file())
    yield from ((p,'job') for p in (store.root/'jobs').glob('*') if p.is_dir())
    parent=store.root/'bundles'
    for pattern in ('xunjia-update-*','xunjia-agent-batch1-*','update-ready'):
        yield from ((p,'bundle') for p in parent.glob(pattern) if (p/'SHA256SUMS.txt').is_file())
    yield from ((p,'partial') for p in parent.glob('.xunjia-incremental-*') if p.is_dir())
    yield from ((p,'quarantine') for p in (prefix/'state/quarantine').glob('fresh-*') if p.is_dir())


def discover(store, prefix):
    # Traverse names outside the operational locks; bound expensive tree fingerprinting per pass.
    cursor=store.get('retention_discovery_after','')
    batch=heapq.nsmallest(64, ((str(p),kind) for p,kind in _discoverable(store,prefix) if str(p)>cursor))
    deadline=time.monotonic()+10
    after=''
    for name,kind in batch:
        if after and time.monotonic()>=deadline:break
        after=name
        path=Path(name)
        try:
            if allowed(path,kind,store,prefix):
                register_artifact(store,path,kind)
        except FileNotFoundError:
            continue  # A deployment can replace an item while discovery is unlocked.
    store.set('retention_discovery_after',after if batch and (len(batch)==64 or after!=batch[-1][0]) else '')


@contextmanager
def deployment_lock(prefix, name):
    fd = os.open(prefix / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@contextmanager
def _directory_fd(directory):
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in directory.parts[1:]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = following
        yield fd
    finally:
        os.close(fd)


def remove_tree(path, expected=None):
    """Pin each parent using no-follow directory fds, then use safe stdlib removal."""
    if not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError('SAFE_RECURSIVE_REMOVAL_UNAVAILABLE')
    with _directory_fd(path.parent) as fd:
        if expected is not None and _identity(path,fd)!=expected:
            raise ValueError('RETENTION_OBJECT_CHANGED')
        mode = os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            shutil.rmtree(path.name, dir_fd=fd)
        elif stat.S_ISREG(mode):
            os.unlink(path.name, dir_fd=fd)
        else:
            raise ValueError('RETENTION_OBJECT_CHANGED')


def configuration_references(prefix, deadline=None):
    """Protect external paths still named by live configuration; never log values."""
    result = set()
    queue = []
    for path in (prefix/'config').rglob('*'):
        _check_deadline(deadline)
        queue.append((path,0))
    visited = set()
    def visit(value, directory, depth, field=''):
        if isinstance(value, dict):
            for key, item in value.items():
                visit(item, directory, depth, str(key).lower())
        elif isinstance(value, list):
            for item in value:
                visit(item, directory, depth, field)
        elif isinstance(value, str) and value and '\n' not in value and '://' not in value:
            is_path = value.startswith('/') or field.endswith(('_file', '_path', '_dir', '_config')) or field in ('path', 'file', 'directory', 'base_bundle')
            if not is_path:
                return
            candidate = Path(value).expanduser()
            alias = (candidate if candidate.is_absolute() else directory / candidate).absolute()
            path = alias.resolve()
            if path not in (prefix, prefix / 'state') and len(path.parts) >= 3:
                result.add(path)
            if alias.is_file() and alias.suffix in ('.json', '.env', '.yaml', '.yml'):
                queue.append((alias, depth + 1))
    while queue:
        _check_deadline(deadline)
        path, depth = queue.pop()
        if path.is_symlink():
            result.add(path.resolve())
        identity = (path.resolve(), path.parent.absolute())
        if not path.is_file() or identity in visited:
            continue
        if depth > 8 or len(visited) >= 512 or path.stat().st_size > 1024 * 1024:
            raise ValueError('CONFIG_REFERENCE_SCAN_LIMIT')
        visited.add(identity)
        if path.suffix == '.json':
            visit(json.loads(path.read_text()), path.parent, depth)
        elif path.suffix in ('.yaml', '.yml'):
            import yaml
            visit(yaml.safe_load(path.read_text()), path.parent, depth)
        elif path.suffix == '.env':
            for line in path.read_text().splitlines():
                if '=' in line and not line.lstrip().startswith('#'):
                    values = shlex.split(line.split('=', 1)[1], comments=True)
                    if len(values) == 1:
                        visit(values[0], path.parent, depth, line.split('=', 1)[0].strip().lower())
    return result


def _eligible(row,path,actual,store,prefix,protected,referenced,builds):
    kind=row['kind']
    if (not _in_namespace(path,kind,store,prefix) or path.parent.resolve()!=path.parent
            or actual.is_symlink() or actual.resolve()!=actual):
        return False
    if any(path==p or p.is_relative_to(path) for p in protected) or any(path.is_relative_to(p) for p in referenced):
        return False
    if kind=='release' and not (actual/'RELEASE.json').is_file():return False
    if kind=='quarantine' and not actual.is_dir():return False
    if kind=='bundle':
        try:version=json.loads((actual/'VERSION.json').read_text())
        except (OSError,ValueError,TypeError):return False
        if not isinstance(version,dict) or not isinstance(version.get('build_id'),str) or version['build_id'] in builds:return False
    if kind=='job':
        with store.db() as db:job=db.execute('SELECT state FROM job WHERE id=?',(path.name,)).fetchone()
        if not job or job[0] not in ('failed','empty','succeeded'):return False
    return True


def _removable(row,path,store,prefix,protected,referenced,builds):
    return (_eligible(row,path,path,store,prefix,protected,referenced,builds)
            and fingerprint(path)[0]==row['fingerprint'])


def _protected(store,prefix,deadline):
    referenced=configuration_references(prefix,deadline)
    protected={prefix/'config',prefix/'state',*referenced}
    current=(prefix/'current').resolve(strict=True)
    builds=set()
    for release in (current, Path(json.loads((current/'RELEASE.json').read_text()).get('previous') or current)):
        protected.add(release.resolve())
        builds.add(json.loads((release/'app/VERSION.json').read_text())['build_id'])
    base=store.get('base_bundle')
    if base:protected.add(Path(base).resolve())
    return protected,referenced,builds


def _trash(record):
    path=Path(record['path'])
    name=hashlib.sha256((str(path)+record['fingerprint']).encode()).hexdigest()
    return path.with_name('.xunjia-retired-'+name)


@contextmanager
def _decision_lock(store,prefix):
    with ExitStack() as locks:
        locks.enter_context(store.lock())
        for name in ('.xunjia-incremental.lock','.xunjia-deploy.lock'):
            locks.enter_context(deployment_lock(prefix,name))
        yield time.monotonic()+1


def _identity(path,fd=None):
    stat_info=path.lstat() if fd is None else os.stat(path.name,dir_fd=fd,follow_symlinks=False)
    return [stat_info.st_dev,stat_info.st_ino]


def _rename(source,destination,identity):
    if source.parent!=destination.parent:
        raise ValueError('RETENTION_DETACH_UNSAFE')
    with _directory_fd(source.parent) as fd:
        if _identity(source,fd)!=identity:raise ValueError('RETENTION_OBJECT_CHANGED')
        # Linux RENAME_NOREPLACE preserves a replacement even if it arrives at the last syscall.
        rename=getattr(ctypes.CDLL(None,use_errno=True),'renameat2',None)
        if rename is None:raise OSError('RETENTION_ATOMIC_RENAME_UNAVAILABLE')
        if rename(fd,os.fsencode(source.name),fd,os.fsencode(destination.name),1)!=0:
            error=ctypes.get_errno()
            raise OSError(error,os.strerror(error))
        os.fsync(fd)


def _recheck(store,record,actual,deadline,journal):
    from .upgrade_barrier import deployment_blockers
    from .upgrade_log_outbox import _generation
    path=Path(record['path']);prefix=store.root.parent.parent
    blockers=deployment_blockers(prefix,deadline=deadline,journal=journal)
    if any(b['kind'] in ('deployment','ledger') or b.get('job_id')==path.name for b in blockers):
        return False
    if blockers and record['kind'] in ('bundle','release','partial'):return False
    with store.db() as db:
        known=db.execute('SELECT kind,fingerprint FROM artifact WHERE path=? AND removed_at IS NULL',(str(path),)).fetchone()
        if not known or tuple(known)!=(record['kind'],record['fingerprint']):return False
        if record['kind']=='job' and _generation(db,path.name)!=record['report']:return False
    refs=_protected(store,prefix,deadline)
    _check_deadline(deadline)
    return _identity(actual)==record['identity'] and _eligible(record,path,actual,store,prefix,*refs)


def _restore_detached(store,record,path,trash):
    from .upgrade_control import set_setting
    # A newly created object at the former pathname belongs to its creator.
    conflict=False
    try:_rename(trash,path,record['identity'])
    except FileExistsError:conflict=True
    with store.db() as db:
        if conflict:set_setting(db,'retention_conflict:'+trash.name,record)
        db.execute("DELETE FROM setting WHERE key='retention_detached'")


def _drain_detached(store,journal=None):
    from .upgrade_barrier import journal_snapshot
    from .upgrade_config_io import sync_directory
    record=store.get('retention_detached')
    if not record:return False
    path=Path(record['path']);trash=_trash(record);prefix=store.root.parent.parent
    if path.parent.resolve()!=path.parent or not _in_namespace(path,record['kind'],store,prefix):
        raise ValueError('RETENTION_DETACH_UNCONFIRMED')
    removed=False
    if os.path.lexists(trash):
        if trash.is_symlink() or _identity(trash)!=record['identity']:
            raise ValueError('RETENTION_DETACH_UNCONFIRMED')
        if not record.get('deleting'):
            # All descendants are verified off the upgrade lock, including very large trees.
            valid=fingerprint(trash)[0]==record['fingerprint']
            if journal is None:journal=journal_snapshot(prefix)
            with _decision_lock(store,prefix) as deadline:
                try:eligible=valid and _recheck(store,record,trash,deadline,journal)
                except (OSError,ValueError):
                    _restore_detached(store,record,path,trash)
                    raise
                if not eligible:
                    _restore_detached(store,record,path,trash)
                    return False
                record['deleting']=True
                store.set('retention_detached',record)
        remove_tree(trash,record['identity'])
        sync_directory(trash.parent,nofollow=True)
        removed=True
        if record['kind']=='quarantine':
            path.with_name(path.name+'.json').unlink(missing_ok=True)
    with store.db() as db:
        if not os.path.lexists(path):
            db.execute('UPDATE artifact SET removed_at=? WHERE path=? AND fingerprint=?',
                       (time.time(),str(path),record['fingerprint']))
        db.execute("DELETE FROM setting WHERE key='retention_detached'")
    return removed


def _detach(row,store,prefix,journal=None):
    from .upgrade_barrier import journal_snapshot
    from .upgrade_log_outbox import freeze_report
    path=Path(row['path'])
    if not os.path.lexists(path):
        with store.db() as db:db.execute('UPDATE artifact SET removed_at=? WHERE path=? AND fingerprint=?',
                                         (time.time(),str(path),row['fingerprint']))
        return False
    if not allowed(path,row['kind'],store,prefix):return False
    identity=_identity(path)
    if fingerprint(path)[0]!=row['fingerprint']:return False
    frozen=freeze_report(store,path.name) if row['kind']=='job' else None
    record={'path':str(path),'kind':row['kind'],'fingerprint':row['fingerprint'],'identity':identity,'report':frozen}
    if journal is None:journal=journal_snapshot(prefix)
    with _decision_lock(store,prefix) as deadline:
        if not _recheck(store,record,path,deadline,journal):return False
        target=_trash(record)
        if os.path.lexists(target):return False
        store.set('retention_detached',record)
        _rename(path,target,identity)
    return _drain_detached(store,journal)


def prune_artifacts(store, prefix):
    from .upgrade_barrier import deployment_blockers,journal_snapshot
    prefix=Path(prefix)
    with deployment_lock(store.root,'retention.lock'):
        _drain_detached(store)
        now=time.time()
        previous=store.get('retention',{})
        if now-previous.get('last_run',0)<3600:return previous
        blocked=removed=0
        journal=journal_snapshot(prefix)
        if any(b['kind'] in ('deployment','ledger') for b in deployment_blockers(prefix,journal=journal)):
            result={'days':30,'last_run':now,'removed':0,'blocked':1,'hint':'部署记录需要核对，已暂停文件清理'}
            store.set('retention',result)
            return result
        discover(store,prefix)
        cursor=store.get('retention_cursor',[0,''])
        horizon=store.get('retention_horizon',now-SECONDS)
        with store.db() as db:
            query='SELECT * FROM artifact WHERE removed_at IS NULL AND created_at<? AND (created_at>? OR (created_at=? AND path>?)) ORDER BY created_at,path LIMIT 100'
            candidates=db.execute(query,(horizon,cursor[0],cursor[0],cursor[1])).fetchall()
            if not candidates:
                horizon=now-SECONDS
                candidates=db.execute(query,(horizon,0,0,'')).fetchall()
        deadline=time.monotonic()+10
        for row in candidates:
            if time.monotonic()>=deadline:break
            cursor=[row['created_at'],row['path']]
            try:
                if _detach(row,store,prefix,journal):removed+=1
                else:blocked+=1
            except TimeoutError:blocked+=1
            except BlockingIOError:
                blocked+=1
                break
            if removed>=10:break
        store.set('retention_cursor',cursor)
        store.set('retention_horizon',horizon)
        result={'days':30,'last_run':now,'removed':removed,'blocked':blocked,
                'hint':'已保留现役、回滚基线及待核对任务；业务数据库不按下载期限删除'}
        store.set('retention',result)
        return result
