"""Durable operator-triggered upgrades. Downloads are consumed exactly once per job."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import fcntl
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import time
import uuid
from fastapi import APIRouter, Body, Request, HTTPException
from fastapi.responses import JSONResponse

ACTIVE = ('queued', 'downloading', 'verifying', 'installing')
MESSAGES = {
    'queued': '升级任务已提交', 'downloading': '正在同步升级包',
    'verifying': '正在校验签名和版本', 'installing': '正在安装，服务将短暂重启',
    'succeeded': '升级完成，服务版本及健康检查通过', 'empty': '暂无待同步的升级包',
    'failed': '升级未完成，请查看错误码',
    'unknown': '任务结果待核对，已暂停再次同步，避免重复消费或安装',
}


class RecoveryBusyError(ValueError):
    pass


def read_signed_local_package(path,*,private=False):
    """Capture bounded bytes once; verification never races a second source read."""
    from relay.upgrade_package import MAX_PACKAGE_BYTES
    from .upgrade_barrier import safe_path
    path=safe_path(path)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid not in (0,os.getuid())
                or info.st_mode & (0o077 if private else 0o022) or not 0<info.st_size<=MAX_PACKAGE_BYTES):
            raise ValueError('UPGRADE_LOCAL_PACKAGE_UNSAFE')
        blob=stream.read(MAX_PACKAGE_BYTES+1)
    if not 0<len(blob)<=MAX_PACKAGE_BYTES:raise ValueError('UPGRADE_PACKAGE_SIZE_INVALID')
    return blob


def private_directory(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError('UPGRADE_STORAGE_SYMLINK')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


class UpgradeStore:
    def __init__(self, root):
        self.root = private_directory(root)
        self.path = self.root / 'upgrades.db'
        if self.path.is_symlink():
            raise ValueError('UPGRADE_STORAGE_SYMLINK')
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS job(
                  id TEXT PRIMARY KEY, state TEXT NOT NULL, owner TEXT NOT NULL,
                  created_at REAL NOT NULL, updated_at REAL NOT NULL,
                  target_build TEXT NOT NULL DEFAULT '', code TEXT NOT NULL DEFAULT '',
                  package_sha256 TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS setting(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS artifact(
                  path TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at REAL NOT NULL,
                  fingerprint TEXT NOT NULL, removed_at REAL);
            ''')
        self.path.chmod(0o600)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA synchronous=FULL')
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def lock(self, *, blocking=False, timeout=0):
        fd = os.open(self.root / 'operation.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    time.sleep(min(0.05, remaining))
            yield
        finally:
            os.close(fd)

    def latest(self):
        with self.db() as db:
            row = db.execute('SELECT * FROM job ORDER BY created_at DESC,rowid DESC LIMIT 1').fetchone()
        return dict(row) if row else None

    def job(self,job_id):
        with self.db() as db:
            row=db.execute('SELECT * FROM job WHERE id=?',(job_id,)).fetchone()
        return dict(row) if row else None

    def recovery_target(self,job_id):
        """A named old job may be reconciled, but never across newer uncertainty."""
        with self.db() as db:
            target=db.execute('SELECT rowid,* FROM job WHERE id=?',(job_id,)).fetchone()
            if target is None:raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
            newer=db.execute('SELECT id,state FROM job WHERE created_at>? OR (created_at=? AND rowid>?)',
                             (target['created_at'],target['created_at'],target['rowid'])).fetchall()
            for job in newer:
                recovery=db.execute('SELECT value FROM setting WHERE key=?',('recovery:'+job['id'],)).fetchone()
                if job['state'] not in ('succeeded','failed','empty') or (
                        recovery is not None and json.loads(recovery[0]).get('state')!='complete'):
                    raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
        return {key:target[key] for key in target.keys() if key!='rowid'}

    def update(self, job_id, state, **fields):
        if state not in MESSAGES or set(fields) - {'target_build', 'code', 'package_sha256', 'result'}:
            raise ValueError('INVALID_UPGRADE_STATE')
        with self.db() as db:
            db.execute('UPDATE job SET state=?,updated_at=?' + ''.join(',' + k + '=?' for k in fields) + ' WHERE id=?',
                       [state, time.time(), *fields.values(), job_id])

    def detail(self, job_id, **fields):
        allowed = {'phase', 'rollback', 'health', 'previous_build', 'code'}
        if set(fields) - allowed:raise ValueError('INVALID_UPGRADE_DETAIL')
        with self.db() as db:
            row = db.execute('SELECT result FROM job WHERE id=?', (job_id,)).fetchone()
            if row is None:raise ValueError('UPGRADE_JOB_NOT_FOUND')
            result = json.loads(row[0])
            if not isinstance(result, dict):result = {}
            result.update(fields)
            db.execute('UPDATE job SET result=?,updated_at=? WHERE id=?',
                       (json.dumps(result), time.time(), job_id))

    def get(self, key, default=None):
        with self.db() as db:
            row = db.execute('SELECT value FROM setting WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db() as db:
            db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, json.dumps(value)))

    def recovery_result(self, job_id, recovery, *, state, code, detail=None):
        """Publish recovery, job and detail together, before diagnostic events."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT result FROM job WHERE id=?', (job_id,)).fetchone()
            if row is None:
                raise ValueError('UPGRADE_JOB_NOT_FOUND')
            result = json.loads(row[0])
            if not isinstance(result, dict):
                result = {}
            if detail is not None:
                if set(detail) - {'phase', 'rollback', 'health', 'previous_build', 'code'}:
                    raise ValueError('INVALID_UPGRADE_DETAIL')
                result.update(detail)
            db.execute('UPDATE job SET state=?,code=?,result=?,updated_at=? WHERE id=?',
                       (state, code, json.dumps(result), time.time(), job_id))
            db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       ('recovery:' + job_id, json.dumps(recovery)))
            if recovery.get('manual_request', {}).get('state') not in ('pending', 'running'):
                db.execute('DELETE FROM setting WHERE key=? AND value=?',
                           ('manual_recovery_job', json.dumps(job_id)))

    def reject_recovery(self, job_id, code):
        recovery = self.get('recovery:' + job_id, {})
        request = recovery.get('manual_request', {})
        if request.get('state') != 'pending':
            return
        request.update(state='rejected', code=code)
        recovery.update(code=code)
        self.recovery_result(job_id, recovery, state='unknown', code='UPGRADE_ROLLBACK_FAILED')


def load_channel(prefix):
    path = Path(prefix) / 'config/upgrade-channel.json'
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 32768:
        raise ValueError('UPGRADE_CHANNEL_NOT_CONFIGURED')
    return validate_channel(json.loads(path.read_text()))


def validate_channel(config):
    if not isinstance(config, dict):
        raise ValueError('UPGRADE_CHANNEL_INVALID')
    from relay.gateway_paths import validate_path
    queue = validate_path(config['queue'])
    if not queue.startswith('xjup_') or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', config['site_id']):
        raise ValueError('UPGRADE_CHANNEL_INVALID')
    if not isinstance(config.get('operators'), list) or not all(isinstance(v, str) and v for v in config['operators']):
        raise ValueError('UPGRADE_OPERATORS_INVALID')
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not isinstance(load_pem_public_key(config['public_key'].encode('ascii')), Ed25519PublicKey):
        raise ValueError('UPGRADE_PUBLIC_KEY_INVALID')
    return config


class UpgradeControl:
    def __init__(self, prefix=None):
        self.app = Path(__file__).resolve().parents[1]
        metadata = self.app / '.deployment.json'
        self.prefix = None
        if metadata.is_file():
            candidate = Path(json.loads(metadata.read_text())['prefix'])
            if candidate.is_absolute() and candidate.resolve() == candidate:
                self.prefix = candidate
        if prefix is not None:
            candidate = Path(prefix)
            if not candidate.is_absolute() or candidate.resolve() != candidate:
                raise ValueError('INVALID_PREFIX')
            self.prefix = candidate

    def worker_paths(self):
        root = self.prefix / 'control'
        if (root / 'installed.json').is_file():
            return root / 'venv/bin/python', root / 'current/deploy/remote_upgrade.py'
        return self.app.parent / 'venv/bin/python', self.app / 'deploy/remote_upgrade.py'

    def configured(self):
        if self.prefix is None:
            raise ValueError('MANAGED_INSTALL_REQUIRED')
        return load_channel(self.prefix)

    def store(self):
        return UpgradeStore(self.prefix / 'state/upgrade')

    def _blockers(self):
        from .upgrade_barrier import deployment_blockers
        return deployment_blockers(self.prefix)

    def _selected_job(self,store,blockers=None):
        blockers=self._blockers() if blockers is None else blockers
        if blockers:
            requested=store.get('manual_recovery_job')
            if requested and any(item.get('job_id')==requested for item in blockers):
                job=store.job(requested)
                if job:return job
            jobs=[]
            for item in blockers:
                if item.get('job_id'):
                    job=store.job(item['job_id'])
                    if job:jobs.append(job)
            return max(jobs,key=lambda job:(job['created_at'],job['updated_at'],job['id'])) if jobs else None
        return store.latest()

    def _settle_download_only(self,store):
        """Called under the operation lock; no download, restore or service action."""
        from .upgrade_barrier import safe_path
        from deploy.upgrade_supervisor import unit_status,validate_unit,unit_quiescent,InstallerNotStopped
        try:
            with ExitStack() as locks:
                for name in ('.xunjia-incremental.lock','.xunjia-deploy.lock'):
                    path=safe_path(self.prefix/name)
                    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
                    locks.callback(os.close,fd)
                    info=os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:return
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                blockers=self._blockers()
                if any(item['kind']!='job' for item in blockers):return
                for item in blockers:
                    job=store.job(item['job_id'])
                    if not job or job['state'] not in ('unknown','downloading'):continue
                    if not re.fullmatch('[0-9a-f]{32}',job['id']):continue
                    detail=json.loads(job['result'])
                    if not isinstance(detail,dict) or detail.get('phase')!='downloading' or detail.get('rollback')!='not_needed':continue
                    if job['code']=='UPGRADE_ROLLBACK_FAILED' or store.get('recovery:'+job['id']) is not None:continue
                    stage=safe_path(store.root/'jobs'/job['id'])
                    if stage.exists():
                        if not stage.is_dir() or any(path.name not in ('package.zip','package.zip.partial') or path.is_symlink() for path in stage.iterdir()):continue
                    records=safe_path(self.prefix/'deployments')
                    if records.exists() and any(json.loads(path.read_text()).get('upgrade_job')==job['id'] for path in records.glob('*.json')):continue
                    ended=True
                    for unit in ('xunjia-upgrade-'+job['id']+'.service','xunjia-upgrade-apply-'+job['id']+'.service'):
                        status=unit_status(unit)
                        validate_unit(unit,status,self.prefix)
                        if not unit_quiescent(unit,status):ended=False
                    if not ended:continue
                    # Keep the observed phase and original error. This closes
                    # local installation uncertainty, not remote delivery truth.
                    detail.update(code=job['code'],reconciled='download_only_no_install')
                    with store.db() as db:
                        db.execute("UPDATE job SET state='failed',code=?,result=?,updated_at=? WHERE id=? AND state=? AND result=?",
                            ('UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL',json.dumps(detail),time.time(),job['id'],job['state'],job['result']))
        except (OSError,ValueError,TypeError,AttributeError,InstallerNotStopped,subprocess.TimeoutExpired):
            return  # Incomplete local proof never authorizes closure.

    def status(self, owner):
        build = ''
        version = (self.prefix / 'app' if self.prefix else self.app) / 'VERSION.json'
        try:
            if version.is_file():
                build = json.loads(version.read_text()).get('build_id', '')
        except (OSError, ValueError, AttributeError):
            pass  # A broken business VERSION must not hide the recovery ledger.
        result = {'enabled': False, 'can_upgrade': False, 'current_build': build,
                  'retention_days': 30, 'job': None}
        try:
            config = self.configured()
        except (ValueError, OSError, KeyError, TypeError):
            result['hint'] = '尚未安装升级通道配置'
            result['config_error'] = 'UPGRADE_CHANNEL_UNAVAILABLE'
            config = None
        if self.prefix is None:
            return result
        if config is not None:
            result.update(enabled=True, can_upgrade='*' in config['operators'] or owner in config['operators'])
        store = self.store()
        blockers=self._blockers()
        result['blockers']=blockers
        job = self._selected_job(store,blockers)
        if blockers:
            result['hint']='；'.join((item.get('job_id') or item.get('record') or 'ledger')+': '+item['code'] for item in blockers[:8])
        # A killed worker must never leave an apparently running job forever or
        # silently re-consume the remote queue. Only the operator can reconcile it.
        if (not (self.prefix / 'control/installed.json').is_file()
                and job and job['state'] in ACTIVE and time.time() - job['updated_at'] > 90):
            try:
                with store.lock():
                    fresh = store.job(job['id'])
                    if fresh and fresh['id'] == job['id'] and fresh['state'] in ACTIVE:
                        store.update(job['id'], 'unknown', code='UPGRADE_WORKER_INTERRUPTED')
                        job = store.job(job['id'])
            except BlockingIOError:
                pass
        if job:
            result['job'] = {k: job[k] for k in ('id', 'state', 'created_at', 'updated_at', 'target_build')}
            detail = json.loads(job['result'])
            if isinstance(detail, dict) and ('phase' in detail or 'rollback' in detail):
                result['job']['detail'] = {key: detail[key] for key in
                    ('phase', 'rollback', 'health', 'previous_build', 'code') if key in detail}
            message = ('目标版本已安装，本次未重复安装或执行健康检查' if job['code'] == 'ALREADY_INSTALLED'
                       else MESSAGES[job['state']])
            if job['code'] in ('NO_INTACT_SUPPORTED_BASE_BUNDLE', 'NO_INTACT_CURRENT_BASE_BUNDLE'):
                message = '自动检查后未找到完整的升级基线，已保留下载包；服务未执行本次升级'
            elif job['code'] == 'INSTALLED_BUILD_NOT_SUPPORTED':
                message = '升级包不支持当前运行版本，服务未执行本次升级'
            elif job['code'] == 'UPGRADE_ROLLBACK_SUCCEEDED':
                message = '升级未成功，已自动恢复旧版并通过健康检查，可继续使用'
            elif job['code'] == 'UPGRADE_FAILED_OLD_VERSION_HEALTHY':
                message = '升级未完成，旧版仍正常运行，可继续使用'
            elif job['code'] == 'UPGRADE_ROLLBACK_FAILED':
                message = '升级未成功，自动恢复未通过检查，请下载诊断日志联系技术支持'
            elif job['code'] == 'UPGRADE_MULTIPLE_PENDING_PACKAGES':
                message = '升级通道存在多个待取包，本次未领取，请联系技术支持整理通道'
            elif job['code'] == 'UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL':
                message = '下载任务已收口，已确认未进入安装；远端投递结果仍待核对，未重放下载'
            result['job']['message'] = message + ((' · ' + job['code']) if job['code'] else '')
            recovery = store.get('recovery:' + job['id'], {})
            request_state = recovery.get('manual_request', {}).get('state')
            result['job']['can_recover'] = bool(result['can_upgrade'] and (
                                               job['state']=='unknown' and job['code']=='UPGRADE_ROLLBACK_FAILED'
                                               or recovery.get('state') in ('pending','running'))
                                               and request_state not in ('pending', 'running'))
            result['job']['recovery'] = {key: recovery[key] for key in
                ('attempts', 'state', 'code', 'original_code') if key in recovery}
            if request_state == 'pending':
                result['job']['recovery'].update(state='pending', code='UPGRADE_RECOVERY_REQUESTED')
                result['job']['message'] = '恢复请求已受理，等待后台执行，请勿重复提交'
            elif request_state == 'running':
                result['job']['message'] = '后台正在恢复旧版，请等待恢复结果'
        result['retention'] = store.get('retention', {'days': 30, 'hint': '等待首次清理'})
        from .upgrade_automation import schedule
        result['schedule'] = schedule(store)
        if job:result['log_delivery'] = store.get('log_delivery:'+job['id'], {'state':'pending'})
        return result

    def start(self, owner, *, scheduled_day=None):
        config = self.configured()
        if '*' not in config['operators'] and owner not in config['operators']:
            raise PermissionError('当前登录账号没有升级权限')
        store = self.store()
        try:
            with store.lock():
                if scheduled_day is not None and store.get('scheduled_day')==scheduled_day:
                    return self.status(owner)
                blockers=self._blockers()
                if blockers:
                    raise ValueError('UPGRADE_BLOCKED：'+str(blockers[0].get('job_id') or blockers[0].get('record') or 'ledger')+' '+blockers[0]['code'])
                identity = uuid.uuid4().hex
                with store.db() as db:
                    now = time.time()
                    db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                               (identity, 'queued', owner, now, now))
                    if scheduled_day is not None:
                        db.execute("INSERT INTO setting VALUES('scheduled_day',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(scheduled_day),))
                from .upgrade_diagnostics import event
                event(store, identity, 'queued', 'UPGRADE_QUEUED')
                self._launch_job(store,identity)
        except BlockingIOError:
            raise ValueError('升级或文件清理正在进行，请稍后重试') from None
        return self.status(owner)

    def _launch_job(self,store,identity,paths=None):
        python,worker=self.worker_paths() if paths is None else paths
        command=['/usr/bin/systemd-run','--unit=xunjia-upgrade-'+identity,
                 '--property=Type=simple','--property=UMask=0077',
                 '--property=Restart=on-failure','--property=RestartSec=3',
                 '--property=KillMode=control-group','--property=TimeoutStopSec=20',
                 str(python),'-I','-B',str(worker),'--prefix',str(self.prefix),'--job',identity]
        # The durable job precedes launch; ambiguous launch never creates a new job.
        try:
            completed=subprocess.run(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15)
            if completed.returncode:store.update(identity,'unknown',code='UPGRADE_START_NOT_CONFIRMED')
        except (OSError,subprocess.TimeoutExpired):
            store.update(identity,'unknown',code='UPGRADE_START_NOT_CONFIRMED')

    def submit_signed(self,owner,package_path):
        """Root-only local admission into the existing supervised upgrade job."""
        if os.geteuid()!=0:raise PermissionError('UPGRADE_LOCAL_ROOT_REQUIRED')
        from relay.upgrade_package import verify_package
        config=self.configured()
        if '*' not in config['operators'] and owner not in config['operators']:
            raise PermissionError('当前登录账号没有升级权限')
        blob=read_signed_local_package(package_path)
        current=lambda:json.loads((self.prefix/'app/VERSION.json').read_text())['build_id']
        verify_package(blob,config['public_key'].encode('ascii'),config['site_id'],current())
        paths=self.worker_paths()
        worker=Path(paths[1]).resolve(strict=True)
        info=worker.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid not in (0,os.getuid()) or info.st_size>1024*1024:
            raise ValueError('UPGRADE_LOCAL_WORKER_UNTRUSTED')
        for parent in worker.parents:
            mode=parent.stat().st_mode
            if mode & 0o022 and not mode & stat.S_ISVTX:raise ValueError('UPGRADE_LOCAL_WORKER_UNTRUSTED')
        tree=ast.parse(worker.read_bytes())
        support=[node.value for node in tree.body if isinstance(node,ast.Assign)
                 and any(isinstance(target,ast.Name) and target.id=='LOCAL_SIGNED_INPUT_VERSION' for target in node.targets)]
        if len(support)!=1 or not isinstance(support[0],ast.Constant) or support[0].value!=1:
            raise ValueError('UPGRADE_LOCAL_WORKER_UNSUPPORTED')
        digest=hashlib.sha256(blob).hexdigest()
        store=self.store()
        with store.lock():
            config=self.configured()
            if '*' not in config['operators'] and owner not in config['operators']:
                raise PermissionError('当前登录账号没有升级权限')
            manifest,_=verify_package(blob,config['public_key'].encode('ascii'),config['site_id'],current())
            with store.db() as db:
                previous=db.execute('SELECT id,state,code FROM job WHERE package_sha256=? ORDER BY created_at LIMIT 1',(digest,)).fetchone()
            if previous:
                return {'job_id':previous['id'],'state':previous['state'],'code':previous['code'],'reused':True}
            blockers=self._blockers()
            if blockers:raise ValueError('UPGRADE_BLOCKED：'+str(blockers[0].get('job_id') or blockers[0]['code']))
            identity=uuid.uuid4().hex
            stage=private_directory(store.root/'jobs'/identity)
            fd=os.open(stage/'package.zip',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'wb') as stream:
                stream.write(blob);stream.flush();os.fsync(stream.fileno())
            fd=os.open(stage,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(fd)
            finally:os.close(fd)
            with store.db() as db:
                db.execute('BEGIN IMMEDIATE')
                now=time.time()
                db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,target_build,package_sha256) VALUES(?,?,?,?,?,?,?)',
                           (identity,'queued',owner,now,now,manifest['target_build'],digest))
                db.execute('INSERT INTO setting VALUES(?,?)',('input:'+identity,json.dumps({'kind':'signed_local','sha256':digest})))
            from .upgrade_retention import register_artifact
            register_artifact(store,stage,'job')
            from .upgrade_diagnostics import event
            event(store,identity,'queued','UPGRADE_LOCAL_SIGNED_ACCEPTED')
            self._launch_job(store,identity,paths)
            job=store.job(identity)
            return {'job_id':identity,'state':job['state'],'code':job['code'],'reused':False}

    def tick(self):
        from .upgrade_automation import tick
        tick(self)

    def resume(self, *, recovery_job=None, recovery_owner=None):
        """Boot recovery shares the worker lock and never replays a download."""
        if self.prefix is None:
            if recovery_job is not None:
                raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
            return
        configured = (self.prefix / 'config/upgrade-channel.json').is_file()
        if not configured and not (self.prefix / 'state/upgrade/upgrades.db').is_file():
            if recovery_job is not None:
                raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
            return
        store = self.store()
        acquired = False
        try:
            with store.lock(timeout=2 if recovery_job is not None else 0):
                acquired = True
                manual_job = store.get('manual_recovery_job')
                try:
                    config = self.configured()
                except (ValueError, OSError, KeyError, TypeError):
                    if manual_job:
                        store.reject_recovery(manual_job, 'UPGRADE_CHANNEL_UNAVAILABLE')
                        return
                    if not configured and recovery_job is None:
                        return
                    raise
                if recovery_owner is not None:
                    if '*' not in config['operators'] and recovery_owner not in config['operators']:
                        raise PermissionError('没有升级恢复权限')
                self._settle_download_only(store)
                selected=recovery_job or manual_job
                job = store.job(selected) if selected else self._selected_job(store)
                if manual_job and not store.job(manual_job):
                    store.reject_recovery(manual_job, 'UPGRADE_RECOVERY_JOB_CHANGED')
                    return
                if selected:
                    try:job=store.recovery_target(selected)
                    except ValueError:
                        if manual_job:store.reject_recovery(manual_job,'UPGRADE_RECOVERY_JOB_CHANGED')
                        if recovery_job is not None:raise
                        return
                if not job:
                    if recovery_job is not None:
                        raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
                    return
                if recovery_job is not None and recovery_job != job['id']:
                    raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
                stage = store.root / 'jobs' / job['id']
                marker = stage / 'control-recovery.json'
                legacy_unknown = (job['state'] == 'unknown' and job['code'] != 'UPGRADE_ROLLBACK_FAILED'
                                  and marker.is_file() and not marker.is_symlink()
                                  and stage.resolve() == stage
                                  and json.loads(marker.read_text()).get('job_id') == job['id']
                                  and not store.get('recovery_attempted:' + job['id'], False))
                recovery = store.get('recovery:' + job['id'], {})
                manual = recovery.get('manual_request', {})
                manual_pending = manual.get('state') == 'pending'
                if manual_pending:
                    config = self.configured()
                    if '*' not in config['operators'] and manual.get('owner') not in config['operators']:
                        store.reject_recovery(job['id'], 'UPGRADE_RECOVERY_PERMISSION_REVOKED')
                        return
                elif manual.get('state') == 'rejected' and recovery_job is None:
                    # A refused request must not become an automatic retry on
                    # the next daemon tick, even with automatic budget left.
                    return
                declared_recovery = (recovery.get('state') in ('running', 'pending')
                                     and (recovery.get('attempts', 0) > 0 or manual_pending))
                retry_recovery = (job['state'] == 'unknown' and job['code'] == 'UPGRADE_ROLLBACK_FAILED') or declared_recovery
                if recovery_job is not None and not retry_recovery:
                    raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
                if job['state'] not in ACTIVE and not legacy_unknown and not retry_recovery:
                    return
                from deploy.upgrade_supervisor import unit_status, validate_unit, unit_quiescent
                unit = 'xunjia-upgrade-' + job['id'] + '.service'
                status = unit_status(unit)
                validate_unit(unit, status, self.prefix)
                if not unit_quiescent(unit, status):
                    if manual_pending:
                        store.reject_recovery(job['id'], 'UPGRADE_RECOVERY_BUSY')
                    if recovery_job is not None:
                        raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
                    return
                if declared_recovery and (job['state']!='unknown' or recovery['state']=='running'
                                          or job['code']!='UPGRADE_ROLLBACK_FAILED'):
                    recovery.setdefault('original_code', recovery.get('code') or 'UPGRADE_WORKER_INTERRUPTED')
                    recovery.update(state='pending', code='UPGRADE_RECOVERY_INTERRUPTED')
                    if manual.get('state') == 'running':
                        manual.update(state='interrupted', code='UPGRADE_RECOVERY_INTERRUPTED')
                    store.recovery_result(job['id'], recovery, state='unknown', code='UPGRADE_ROLLBACK_FAILED',
                        detail={'phase': 'unknown', 'rollback': 'unknown', 'health': 'unverified'})
                    job.update(state='unknown', code='UPGRADE_ROLLBACK_FAILED')
                    legacy_unknown = False
                    from .upgrade_diagnostics import event
                    event(store, job['id'], 'recovery', 'UPGRADE_RECOVERY_INTERRUPTED')
                if retry_recovery and recovery_job is None and not manual_pending and recovery.get('attempts', 0) >= 3:
                    return
                if legacy_unknown:
                    # The legacy worker may write unknown after capsule failure.
                    # Persist the handoff before recovery so another reboot can
                    # continue an interrupted recovery, never a fresh download.
                    with store.db() as db:
                        db.execute("UPDATE job SET state='installing',updated_at=? WHERE id=?", (time.time(), job['id']))
                        db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   ('recovery_attempted:' + job['id'], 'true'))
                    job['state'] = 'installing'
                if job['state'] != 'queued':
                    from deploy.remote_upgrade import recover_interrupted
                    stage = private_directory(store.root / 'jobs' / job['id'])
                    if manual_pending:
                        recover_interrupted(store, self.prefix, job, stage, recovery_owner=manual['owner'])
                    else:
                        recover_interrupted(store, self.prefix, job, stage)
                    return
                python, worker = self.worker_paths()
                command = ['/usr/bin/systemd-run', '--unit=xunjia-upgrade-' + job['id'],
                           '--property=Type=simple', '--property=UMask=0077',
                           '--property=Restart=on-failure', '--property=RestartSec=3',
                           '--property=KillMode=control-group', '--property=TimeoutStopSec=20',
                           str(python), '-I', '-B', str(worker), '--prefix', str(self.prefix), '--job', job['id']]
                result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                if result.returncode:
                    from .upgrade_diagnostics import event
                    event(store, job['id'], 'recovery', 'UPGRADE_RECOVERY_START_PENDING')
        except BlockingIOError:
            if acquired:
                raise
            if recovery_job is not None:
                raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY') from None
            return

    def recover(self, owner, job_id):
        config = self.configured()
        if '*' not in config['operators'] and owner not in config['operators']:
            raise PermissionError('没有升级恢复权限')
        store = self.store()
        try:
            with store.lock(timeout=2):
                config = self.configured()
                if '*' not in config['operators'] and owner not in config['operators']:
                    raise PermissionError('没有升级恢复权限')
                job = store.recovery_target(job_id)
                if not job:
                    raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
                recovery = store.get('recovery:' + job_id, {})
                if not (job['state']=='unknown' and job['code']=='UPGRADE_ROLLBACK_FAILED'
                        or recovery.get('state') in ('pending','running')):
                    raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
                from deploy.upgrade_supervisor import unit_status, validate_unit, unit_quiescent
                for unit in ('xunjia-upgrade-' + job_id + '.service',
                             'xunjia-upgrade-apply-' + job_id + '.service'):
                    status = unit_status(unit)
                    validate_unit(unit, status, self.prefix)
                    if not unit_quiescent(unit, status):
                        raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
                if recovery.get('manual_request', {}).get('state') not in ('pending', 'running'):
                    recovery['manual_request'] = {'owner': owner, 'state': 'pending', 'requested_at': time.time()}
                    with store.db() as db:
                        db.execute('BEGIN IMMEDIATE')
                        db.execute("UPDATE job SET state='unknown',code='UPGRADE_ROLLBACK_FAILED',updated_at=? WHERE id=?",
                                   (time.time(),job_id))
                        db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   ('recovery:' + job_id, json.dumps(recovery)))
                        db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                   ('manual_recovery_job', json.dumps(job_id)))
        except BlockingIOError:
            raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY') from None
        return self.status(owner)

    def maintain(self):
        if self.prefix is None:
            return
        if not (self.prefix / 'config/upgrade-channel.json').is_file():
            return
        store = None
        try:
            self.configured()
            from .upgrade_retention import prune_artifacts
            store = self.store()
            with store.lock():
                if self._blockers():
                    return
                prune_artifacts(store, self.prefix)
        except BlockingIOError:
            return
        except Exception as exc:
            if store is not None:
                store.set('retention', {'days': 30, 'last_run': time.time(), 'removed': 0,
                    'blocked': 1, 'code': type(exc).__name__, 'hint': '文件清理未完成，请查看运行诊断'})
            raise


def upgrade_router(control):
    router = APIRouter(prefix='/api/system/upgrade')

    @router.get('')
    def status(request: Request):
        data = control.status(request.state.user.user_id)
        institution = getattr(request.app.state, 'institution', None)
        archive = getattr(institution, 'download_retention', None)
        if archive:
            retention = data.setdefault('retention', {'days': 30})
            retention['removed'] = retention.get('removed', 0) + archive.get('payloads_removed', 0) + archive.get('media_removed', 0)
            retention['blocked'] = retention.get('blocked', 0) + archive.get('protected', 0) + len(archive.get('errors', []))
            note = '下载缓存保留30天；消息、附件正文和去重记录已入库保留，未完成或待核对数据受保护'
            if archive.get('state') == 'error' or archive.get('errors'):
                note = '附件或原包清理未完成；' + note
            retention['hint'] = (retention.get('hint', '') + '；' + note).lstrip('；')
        return {'ok': True, 'data': data}

    @router.post('')
    def start(request: Request, body: dict = Body(default_factory=dict)):
        if body:
            raise ValueError('升级使用服务端固定通道，无需提交路径或命令')
        return {'ok': True, 'data': control.start(request.state.user.user_id)}

    @router.put('/schedule')
    def change_schedule(request: Request, body: dict = Body(default_factory=dict)):
        from .upgrade_automation import save_schedule
        try:return {'ok':True,'data':save_schedule(control,request.state.user.user_id,body)}
        except BlockingIOError:raise HTTPException(409,'升级正在处理，请稍后保存调度配置') from None

    @router.post('/{job_id}/recover', status_code=202)
    def recover(request: Request, job_id: str, body: dict = Body(default_factory=dict)):
        if body:raise ValueError('恢复只核对当前任务，无需提交参数')
        try:
            return {'ok': True, 'data': control.recover(request.state.user.user_id, job_id)}
        except RecoveryBusyError:
            return JSONResponse({'ok': False, 'code': 'UPGRADE_RECOVERY_BUSY',
                'hint': '恢复正在处理，请稍后重试当前任务'}, status_code=409,
                headers={'Retry-After': '2'})

    @router.get('/{job_id}/diagnostics')
    def diagnostics(request: Request, job_id: str):
        from .upgrade_diagnostics import snapshot
        if control.prefix is None:raise ValueError('MANAGED_INSTALL_REQUIRED')
        return {'ok': True, 'data': snapshot(control.store(), job_id)}

    @router.get('/{job_id}/log')
    def download_log(request: Request, job_id: str):
        from .upgrade_diagnostics import log_text
        from fastapi.responses import Response
        if control.prefix is None:raise ValueError('MANAGED_INSTALL_REQUIRED')
        body = log_text(control.store(), job_id)
        return Response(body, media_type='text/plain', headers={
            'Content-Disposition': 'attachment; filename="xunjia-upgrade-' + job_id + '.txt"',
            'Cache-Control': 'no-store'})
    return router
