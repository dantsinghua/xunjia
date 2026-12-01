"""Legacy five-text credentials with a recoverable private write transaction.

Only committed legacy texts are authoritative across upgrade and rollback.
Runtime locks, revisions and journals are outside the protected config tree.
"""
from __future__ import annotations
import base64
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
import time
from typing import Any
import uuid
from server.upgrade_config_io import atomic_write, sync_directory, unique_object
from server.quote_deployment import deployment_guard, managed_prefix, safe_path

_FILES={'account':'account.txt','sid':'sid.txt','cookie':'cookie.txt','device_id':'device_id.txt','password':'password.txt'}
_SECRETS=('sid','cookie','device_id','password')
_LOCK=threading.RLock()
_LOCAL=threading.local()
_JOURNAL='credential-transaction.json'
_META='credential-revision.json'
_FIELD_MAX_BYTES=65536
_JOURNAL_MAX_BYTES=1024*1024
_LOCK_TIMEOUT_S=0.05

class QuoteCredentialsBusy(ValueError):
    code='QUOTE_CREDENTIAL_BUSY'
    def __init__(self):
        super().__init__('行情凭据正在被其他操作占用，请稍后刷新或重试')

class QuoteFileLease:
    """行情连接与配置的跨进程独占租约，可随会话转交，也可限定在 with 作用域。"""
    def __enter__(self):
        if self.file is not None:
            raise QuoteCredentialsBusy()
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()

    def __init__(self,path):self.path=path;self.file=None
    def acquire(self):
        safe_path(self.path)
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.path.parent.stat().st_mode & 0o077:raise ValueError('QUOTE_CREDENTIAL_PERMISSIONS_INVALID')
        fd=os.open(self.path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        self.file=os.fdopen(fd,'r+b')
        try:
            if os.fstat(fd).st_mode & 0o077:raise OSError('QUOTE_CREDENTIAL_PERMISSIONS_INVALID')
            if os.name=='nt':
                import msvcrt
                if self.path.stat().st_size==0:self.file.write(b'0');self.file.flush()
                self.file.seek(0);msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            self.release();raise QuoteCredentialsBusy() from None
        except BaseException:
            self.release();raise
    def release(self):
        if self.file is not None:self.file.close();self.file=None

def config_dir() -> Path:
    raw=os.environ.get('QB_CONFIG_DIR','').strip()
    return safe_path(Path(raw).expanduser() if raw else Path.home()/'.config/qb')

def resolve_runtime_directory(directory=None,runtime_directory=None,*,state_directory=None) -> Path:
    folder=safe_path(directory or config_dir())
    identity=hashlib.sha256(str(folder).encode()).hexdigest()
    prefix=managed_prefix(folder)
    if runtime_directory is not None:
        runtime=safe_path(runtime_directory)
    else:
        state=state_directory or os.environ.get('XUNJIA_STATE_DIR','').strip()
        if state:runtime=safe_path(state)/'quote'/identity
        elif prefix is not None:runtime=prefix/'state/quote'/identity
        else:runtime=folder.parent/'.quote-runtime'/identity
    runtime=safe_path(runtime)
    if runtime==folder or runtime.is_relative_to(folder) or (prefix is not None and runtime.is_relative_to(prefix/'config')):
        raise ValueError('QUOTE_CREDENTIAL_RUNTIME_PATH_INVALID')
    return runtime

def _private_directory(path,*,create=False):
    path=safe_path(path)
    if create:path.mkdir(parents=True,exist_ok=True,mode=0o700)
    if path.exists() and (not path.is_dir() or path.stat().st_mode & 0o077 or path.stat().st_uid!=os.getuid()):
        raise ValueError('QUOTE_CREDENTIAL_PERMISSIONS_INVALID')
    return path

@contextmanager
def configuration_lock(directory=None,runtime_directory=None):
    folder=safe_path(directory or config_dir())
    runtime=resolve_runtime_directory(folder,runtime_directory)
    if not _LOCK.acquire(timeout=_LOCK_TIMEOUT_S):raise QuoteCredentialsBusy()
    with ExitStack() as held_locks:
        held_locks.callback(_LOCK.release)
        held = getattr(_LOCAL, 'held', None)
        if held is None:
            held = _LOCAL.held = set()
        if runtime not in held:
            _private_directory(runtime,create=True)
            fd=os.open(runtime/'credentials.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            held_locks.callback(os.close, fd)
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid!=os.getuid():
                raise ValueError('QUOTE_CREDENTIAL_PERMISSIONS_INVALID')
            deadline=time.monotonic()+_LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise QuoteCredentialsBusy() from None
                    time.sleep(min(0.005,remaining))
            held.add(runtime)
            held_locks.callback(held.remove, runtime)
        # 只有取得系统锁的最外层持有者释放它。嵌套快照共享本线程的保护范围。
        yield runtime

def _image(path,*,max_size=_FIELD_MAX_BYTES):
    path=safe_path(path)
    if not path.exists():return None
    info=path.stat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400,0o600) or info.st_uid!=os.getuid() or info.st_nlink!=1 or info.st_size>max_size:
        raise ValueError('QUOTE_CREDENTIAL_PERMISSIONS_INVALID')
    return {'data':base64.b64encode(path.read_bytes()).decode(),'mode':stat.S_IMODE(info.st_mode)}

def _images(folder):
    _private_directory(folder)
    return {key:_image(folder/name) for key,name in _FILES.items()}

def _values(images):
    try:return {key:base64.b64decode(value['data'],validate=True).decode('utf-8-sig').strip() if value is not None else '' for key,value in images.items()}
    except (ValueError,UnicodeError):raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED') from None

def _json(path):
    image=_image(path,max_size=_JOURNAL_MAX_BYTES if path.name==_JOURNAL else _FIELD_MAX_BYTES)
    if image is None:return None
    try:
        value=json.loads(base64.b64decode(image['data']),object_pairs_hook=unique_object)
        if not isinstance(value,dict):raise ValueError()
        return value
    except (ValueError,UnicodeError):raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED') from None

def _sync(directory):
    sync_directory(directory, nofollow=True)

def _publish(path,data,mode,runtime):
    # The protected config tree never contains lock, journal or staging files.
    atomic_write(path, data, mode=mode, directory=runtime, prefix='.quote-stage-')

def _json_bytes(path,value):
    data=json.dumps(value,ensure_ascii=False,sort_keys=True).encode()
    if len(data)>(_JOURNAL_MAX_BYTES if path.name==_JOURNAL else _FIELD_MAX_BYTES):
        raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED: serialized metadata exceeds read limit')
    return data

def _publish_json(path,value,runtime):
    _publish(path,_json_bytes(path,value),0o600,runtime)
    _sync(path.parent)

def _fingerprint(images):
    return hashlib.sha256(json.dumps(images,sort_keys=True).encode()).hexdigest()

def _revision_locked(runtime,images):
    meta=_json(runtime/_META)
    fingerprint=_fingerprint(images)
    if meta is not None and (set(meta)!={'revision','fingerprint'} or
        any(not isinstance(meta.get(key),str) or len(meta[key])!=size or any(c not in '0123456789abcdef' for c in meta[key])
            for key,size in (('revision',32),('fingerprint',64)))):
        raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED')
    if meta is None or meta['fingerprint']!=fingerprint:
        meta={'revision':uuid.uuid4().hex,'fingerprint':fingerprint}
        _publish_json(runtime/_META,meta,runtime)
    return meta['revision']

def _check_candidate(folder,values):
    candidate=_json(folder/'credentials.json')
    if candidate is not None and (set(candidate)!={'revision','values'} or candidate.get('values')!=values or
        not isinstance(candidate.get('revision'),str) or not candidate['revision']):
        raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED: conflicting candidate JSON preserved')
    return candidate is not None

def _retire_candidate(folder,runtime):
    if _check_candidate(folder,_values(_images(folder))):
        os.replace(folder/'credentials.json',runtime/('retired-credentials-'+uuid.uuid4().hex+'.json'))
        _sync(folder);_sync(runtime)

def _discard_retired(runtime):
    """A retired candidate only ever equals committed values; once a transaction settles it is redundant."""
    removed=False
    for path in runtime.glob('retired-credentials-*.json'):
        if path.is_file() and not path.is_symlink():path.unlink();removed=True
    if removed:_sync(runtime)

def _checked_images(folder,runtime):
    if safe_path(runtime/_JOURNAL).exists():raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED')
    images=_images(folder)
    values = _values(images)
    _check_candidate(folder, values)
    return images, values

def _snapshot_locked(folder, runtime):
    return _checked_images(folder, runtime)[0]

@contextmanager
def _read_snapshot(directory, runtime_directory):
    folder = safe_path(directory or config_dir())
    with configuration_lock(folder, runtime_directory) as runtime:
        images, values = _checked_images(folder, runtime)
        yield runtime, images, values

def _public_values(values, revision):
    return {'account': values['account'], 'revision': revision,
            **{key+'_set': bool(values[key]) for key in _SECRETS}}

def snapshot(directory=None,runtime_directory=None) -> dict[str,str]:
    with _read_snapshot(directory, runtime_directory) as (_, _, values):
        return values

def public_view(directory=None,runtime_directory=None) -> dict[str,Any]:
    with _read_snapshot(directory, runtime_directory) as (runtime, images, values):
        return _public_values(values, _revision_locked(runtime, images))

def revision(directory=None,runtime_directory=None) -> str:
    return public_view(directory,runtime_directory)['revision']

def session_revision(values,directory=None,runtime_directory=None) -> str:
    """Bind a login to the exact session and user edit revision read beforehand."""
    with _read_snapshot(directory, runtime_directory) as (runtime, images, saved):
        if saved != values:
            raise ValueError('QUOTE_CONFIG_CHANGED_RELOAD：行情配置已变化，请刷新后重试')
        return _revision_locked(runtime,images)

def stop_intent(runtime_directory,*,pending=None):
    """A stop marker is private runtime state, independent of deployment locks."""
    runtime=_private_directory(runtime_directory,create=pending is True)
    path=safe_path(runtime/'collector-stop.json')
    if pending is True:
        _publish_json(path,{'enabled':False},runtime)
    elif pending is False:
        if path.exists():
            _json(path)
            path.unlink();_sync(runtime)
    else:
        value=_json(path)
        if value is not None and value!={'enabled':False}:
            raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED')
        return value is not None

def resolve_device_id(cookie: str, device_id: str, *, explicit: bool = True) -> str:
    """A Cookie device overrides an implicit saved value, never an explicit conflict."""
    found=None;seen=set()
    for part in cookie.split(';'):
        name,separator,value=part.strip().partition('=')
        name=name.strip()
        if not separator:
            if name=='device_id':raise ValueError('Cookie 中设备标识格式无效，请重新复制 Cookie')
            continue
        if name in seen:raise ValueError('Cookie 中存在重复字段，请重新复制 Cookie')
        seen.add(name)
        if name!='device_id':continue
        value=value.strip()
        if len(value)>=2 and value.startswith('"') and value.endswith('"'):value=value[1:-1]
        # Cookie octets are ASCII; preserve the actual salt without URL decoding.
        if not value or len(value)>256 or any(ord(c)<33 or ord(c)>126 or c in '",;\\' for c in value):
            raise ValueError('Cookie 中设备标识格式无效，请重新复制 Cookie')
        found=value
    device_id=device_id.strip()
    if found is not None:
        if explicit and device_id and found!=device_id:
            raise ValueError('填写的设备标识与 Cookie 不一致，请使用同一次登录的凭据')
        return found
    return device_id
def merged(body: Any, directory: Path | None = None, runtime_directory: Path | None = None) -> dict[str,str]:
    if not isinstance(body,dict) or set(body)-set(_FILES):
        raise ValueError('行情配置只接受账号、密码、SID、Cookie和设备标识')
    result=snapshot(directory,runtime_directory)
    account=body.get('account',result['account'])
    if isinstance(account,str) and account.strip()!=result['account']:
        # Identity changes must supply their own password or complete session.
        fresh_password=isinstance(body.get('password'),str) and bool(body['password'].strip())
        fresh_session=bool(body.get('cookie') or body.get('sid')) and bool(body.get('device_id') or 'device_id=' in str(body.get('cookie','')))
        if not fresh_password and not fresh_session:
            raise ValueError('切换行情账号必须填写该账号的新密码或完整会话，不能沿用已保存秘密')
        result={key:'' for key in _FILES}
    for key,raw in body.items():
        if raw is None and key in _SECRETS: continue
        if not isinstance(raw,str): raise ValueError('行情配置字段必须是文本')
        if any(ord(c)<32 or ord(c)==127 for c in raw): raise ValueError('行情配置不能包含换行或控制字符')
        value=raw.strip()
        if len(value.encode('utf-8'))>(32768 if key=='cookie' else 4096 if key in ('sid','password') else 256):
            raise ValueError('行情配置字段过长')
        if key not in _SECRETS or value: result[key]=value
    explicit=isinstance(body.get('device_id'),str) and bool(body['device_id'].strip())
    result['device_id']=resolve_device_id(result['cookie'],result['device_id'],explicit=explicit)
    return result

def _validate_journal(record,folder):
    try:
        if set(record)!={'version','directory','phase','old','new','old_revision','new_revision'}:raise ValueError()
        if record['version']!=1 or record['directory']!=str(folder) or record['phase'] not in ('PREPARED','COMMITTED'):raise ValueError()
        for name in ('old_revision','new_revision'):
            if not isinstance(record[name],str) or len(record[name])!=32 or any(c not in '0123456789abcdef' for c in record[name]):raise ValueError()
        for name in ('old','new'):
            if not isinstance(record[name],dict) or set(record[name])!=set(_FILES):raise ValueError()
            for image in record[name].values():
                if image is None:
                    if name=='new':raise ValueError()
                    continue
                if not isinstance(image,dict) or set(image)!={'data','mode'}:raise ValueError()
                if image['mode'] not in (0o400,0o600) or not isinstance(image['data'],str):raise ValueError()
                if len(base64.b64decode(image['data'],validate=True))>_FIELD_MAX_BYTES:raise ValueError()
        _values(record['old']);_values(record['new'])
    except (ValueError,KeyError,TypeError):raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED') from None

def _recover(folder,runtime):
    record=_json(runtime/_JOURNAL)
    if record is None:return {'recovered':False,'phase':'none'}
    _validate_journal(record,folder)
    # Our writer retires a matching candidate before PREPARED. A candidate
    # appearing beside a pending transaction is foreign; preserve both first.
    if safe_path(folder/'credentials.json').exists():
        raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED: candidate beside pending transaction')
    current=_images(folder)
    if any(current[key] not in (record['old'][key],record['new'][key]) for key in _FILES):
        raise ValueError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED: third value preserved')
    chosen='old' if record['phase']=='PREPARED' else 'new'
    _private_directory(folder,create=True)
    for key,name in _FILES.items():
        image=record[chosen][key]
        if current[key]==image:continue
        if image is None:(folder/name).unlink()
        else:_publish(folder/name,base64.b64decode(image['data']),image['mode'],runtime)
    _sync(folder)
    _publish_json(runtime/_META,{'revision':record[chosen+'_revision'],'fingerprint':_fingerprint(record[chosen])},runtime)
    (runtime/_JOURNAL).unlink();_sync(runtime)
    _discard_retired(runtime)
    return {'recovered':True,'phase':record['phase']}

def recover_for_deployment(directory,runtime_directory=None,*,state_directory=None):
    """Internal: caller already holds deployment EX and proved service quiescent."""
    folder=safe_path(directory)
    runtime=resolve_runtime_directory(folder,runtime_directory,state_directory=state_directory)
    with configuration_lock(folder,runtime):
        result=_recover(folder,runtime)
        return {**result,'revision':_revision_locked(runtime,_snapshot_locked(folder,runtime))}

def load_for_probe(directory=None,runtime_directory=None) -> tuple[str,str,str]:
    values=merged({},directory,runtime_directory)
    return values['cookie'],values['device_id'],values['sid']

def save_quote(body:Any,directory=None,*,expected_revision=None,runtime_directory=None,session_values=None) -> dict[str,Any]:
    folder=safe_path(directory or config_dir())
    with deployment_guard(folder),configuration_lock(folder,runtime_directory) as runtime:
        _recover(folder,runtime)
        images, current = _checked_images(folder,runtime)
        old_revision=_revision_locked(runtime,images)
        if expected_revision is not None and expected_revision!=old_revision:
            raise ValueError('QUOTE_CONFIG_CHANGED_RELOAD：行情配置已变化，请刷新后重试')
        if session_values is not None and current!=session_values:
            raise ValueError('QUOTE_CONFIG_CHANGED_RELOAD：行情会话已变化，请刷新后重试')
        values=merged(body,folder,runtime)
        if session_values is not None and any(values[key]!=session_values[key] for key in ('account','password')):
            raise ValueError('QUOTE_CONFIG_CHANGED_RELOAD：续期不能修改账号或密码')
        for key,value in values.items():
            limit=32768 if key=='cookie' else 4096 if key in ('sid','password') else 256
            if len(value.encode())>limit or any(ord(c)<32 or ord(c)==127 for c in value):
                raise ValueError('QUOTE_CREDENTIAL_VALUES_INVALID')
        _private_directory(folder,create=True)
        if folder.stat().st_dev!=runtime.stat().st_dev:raise ValueError('QUOTE_CREDENTIAL_FILESYSTEM_MISMATCH')
        new={key:{'data':base64.b64encode((values[key]+'\n').encode()).decode(),'mode':0o600} for key in _FILES}
        # Session renewal updates the fingerprint atomically without invalidating
        # an unchanged user edit revision. The full prior session remains a CAS.
        new_revision=old_revision if session_values is not None else uuid.uuid4().hex
        record={'version':1,'directory':str(folder),'phase':'PREPARED','old':images,'new':new,
                'old_revision':old_revision,'new_revision':new_revision}
        _validate_journal(record,folder)
        _json_bytes(runtime/_JOURNAL,record)
        _retire_candidate(folder,runtime)
        _publish_json(runtime/_JOURNAL,record,runtime)
        for key,name in _FILES.items():
            if images[key]!=new[key]:_publish(folder/name,base64.b64decode(new[key]['data']),0o600,runtime)
        _sync(folder)
        # Recovery of a COMMITTED record restores only the new images, so the
        # previous secrets need not stay in the journal past this point.
        record.update(phase='COMMITTED',old={key:None for key in _FILES})
        _publish_json(runtime/_JOURNAL,record,runtime)
        _publish_json(runtime/_META,{'revision':new_revision,'fingerprint':_fingerprint(new)},runtime)
        (runtime/_JOURNAL).unlink();_sync(runtime)
        _discard_retired(runtime)
        return _public_values(values, new_revision)
