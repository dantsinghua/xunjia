"""Durable operator-triggered upgrades. Downloads are consumed exactly once per job."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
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


JOB_MESSAGES = {
    'NO_INTACT_SUPPORTED_BASE_BUNDLE': '自动检查后未找到完整的升级基线，已保留下载包；服务未执行本次升级',
    'NO_INTACT_CURRENT_BASE_BUNDLE': '自动检查后未找到完整的升级基线，已保留下载包；服务未执行本次升级',
    'INSTALLED_BUILD_NOT_SUPPORTED': '升级包不支持当前运行版本，服务未执行本次升级',
    'UPGRADE_ROLLBACK_SUCCEEDED': '升级未成功，已自动恢复旧版并通过健康检查，可继续使用',
    'UPGRADE_FAILED_OLD_VERSION_HEALTHY': '升级未完成，旧版仍正常运行，可继续使用',
    'UPGRADE_ROLLBACK_FAILED': '升级未成功，自动恢复未通过检查，请下载诊断日志联系技术支持',
    'UPGRADE_MULTIPLE_PENDING_PACKAGES': '升级通道存在多个待取包，本次未领取，请联系技术支持整理通道',
    'UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL': '下载任务已收口，已确认未进入安装；远端投递结果仍待核对，未重放下载',
    'UPGRADE_PENDING_RETRY': '队列查询暂时未完成，将在授权窗口内重试原任务',
    'UPGRADE_LAUNCH_RETRY_EXHAUSTED': '升级进程多次未接管任务；已停止启动，请检查系统服务',
    'UPGRADE_SCHEDULE_EXPIRED': '本次自动任务的时间、权限或通道已改变，未领取升级包',
    'UPGRADE_LAUNCH_CLOSED_NO_DOWNLOAD': '原任务启动未确认；已核实单元静止且无领取记录，任务已收口',
    'UPGRADE_FINALIZATION_UNCONFIRMED': '安装结果待核对；可重新检查安装回执和当前版本',
}


def is_operator(config, owner):
    return '*' in config['operators'] or owner in config['operators']


def require_operator(config, owner, reason='当前登录账号没有升级权限'):
    if not is_operator(config, owner):
        raise PermissionError(reason)
    return config


def set_setting(db, key, value):
    db.execute('INSERT INTO setting VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, json.dumps(value)))


def _job_detail(db, job_id):
    row = db.execute('SELECT result FROM job WHERE id=?', (job_id,)).fetchone()
    if row is None:
        raise ValueError('UPGRADE_JOB_NOT_FOUND')
    result = json.loads(row[0])
    return result if isinstance(result, dict) else {}


DETAIL_FIELDS = ('phase', 'rollback', 'health', 'previous_build', 'code')
# deploy.upgrade_supervisor.InstallerNotStopped codes. Recovery re-proves both
# units before any action, so these remain retryable instead of a permanent barrier.
INSTALLER_STOP_CODES = frozenset({
    'INSTALLER_STOP_NOT_CONFIRMED', 'INSTALLER_STATUS_UNAVAILABLE', 'INSTALLER_CGROUP_STATUS_UNAVAILABLE',
    'INSTALLER_CGROUP_MODE_UNPROVEN', 'INSTALLER_CGROUP_UNREVIEWED', 'INSTALLER_UNIT_INVALID',
    'INSTALLER_UNIT_IDENTITY_UNPROVEN', 'INSTALLER_UNIT_ALIAS_UNREVIEWED', 'INSTALLER_COMMAND_IDENTITY_UNPROVEN',
})
RECOVERABLE_CODES = frozenset({'UPGRADE_ROLLBACK_FAILED'}) | INSTALLER_STOP_CODES


def installer_unconfirmed(job):
    return job['state'] == 'unknown' and job['code'] in INSTALLER_STOP_CODES


class RecoveryBusyError(ValueError):
    pass


def check_release_sequence(store, source):
    """Reject a signed capsule not newer than the highest sequence already installed here.

    Transition: until the first sequenced capsule is installed, unsequenced
    capsules stay acceptable; afterwards every capsule must carry a sequence.
    """
    from relay.upgrade_package import capsule_sequence
    sequence = capsule_sequence(source)
    installed = store.get('release_sequence')
    if sequence is None:
        if installed is not None:
            raise ValueError('UPGRADE_SEQUENCE_REQUIRED')
    elif installed is not None and sequence <= installed:
        raise ValueError('UPGRADE_DOWNGRADE_REJECTED')
    return sequence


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
        with closing(connection), connection:
            yield connection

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

    def latest(self, job_ids=None):
        # Admission order survives a wall-clock correction and equal timestamps.
        where = '' if job_ids is None else 'WHERE id IN (SELECT value FROM json_each(?))'
        args = () if job_ids is None else (json.dumps(job_ids),)
        with self.db() as db:
            row = db.execute(f'SELECT * FROM job {where} ORDER BY rowid DESC LIMIT 1', args).fetchone()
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
            newer=db.execute('SELECT id,state FROM job WHERE rowid>?', (target['rowid'],)).fetchall()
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
        if not set(fields).issubset(DETAIL_FIELDS):raise ValueError('INVALID_UPGRADE_DETAIL')
        with self.db() as db:
            result = _job_detail(db, job_id)
            result.update(fields)
            db.execute('UPDATE job SET result=?,updated_at=? WHERE id=?',
                       (json.dumps(result), time.time(), job_id))

    def get(self, key, default=None):
        with self.db() as db:
            row = db.execute('SELECT value FROM setting WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db() as db:
            set_setting(db, key, value)

    def recovery_result(self, job_id, recovery, *, state, code, detail=None, notify=False):
        """Publish recovery, job and detail together, before diagnostic events."""
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            result = _job_detail(db, job_id)
            if detail is not None:
                if not set(detail).issubset(DETAIL_FIELDS):
                    raise ValueError('INVALID_UPGRADE_DETAIL')
                result.update(detail)
            db.execute('UPDATE job SET state=?,code=?,result=?,updated_at=? WHERE id=?',
                       (state, code, json.dumps(result), time.time(), job_id))
            set_setting(db, 'recovery:' + job_id, recovery)
            if notify:
                set_setting(db, 'terminal_notice:' + job_id,
                            {'at':time.time(), 'phase':state, 'code':code, 'details':detail or {}})
            if recovery.get('manual_request', {}).get('state') not in ('pending', 'running'):
                db.execute('DELETE FROM setting WHERE key=? AND value=?',
                           ('manual_recovery_job', json.dumps(job_id)))
        if notify:
            from .upgrade_diagnostics import try_terminal_notice
            try_terminal_notice(self, job_id)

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
    if path.parent.resolve()!=path.parent:
        raise ValueError('UPGRADE_CHANNEL_NOT_CONFIGURED')
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as source:
            info=os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size>32768
                    or (Path(prefix)/'.business').is_dir() and info.st_uid!=0):
                raise ValueError('UPGRADE_CHANNEL_NOT_CONFIGURED')
            return validate_channel(json.loads(source.read(32769)))
    except OSError:
        raise ValueError('UPGRADE_CHANNEL_NOT_CONFIGURED') from None


def validate_channel(config):
    if not isinstance(config, dict):
        raise ValueError('UPGRADE_CHANNEL_INVALID')
    from relay.gateway_paths import validate_path
    from .upgrade_automation import LOG_QUEUE
    queue = validate_path(config['queue'])
    site = config.get('site_id')
    if (not isinstance(site,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',site)
            or not queue.startswith('xjup_') or queue==LOG_QUEUE
            or (site=='yingmi-158')!=(queue=='xjup_158_v1')):
        raise ValueError('UPGRADE_CHANNEL_INVALID')
    if not isinstance(config.get('operators'), list) or not all(isinstance(v, str) and v for v in config['operators']):
        raise ValueError('UPGRADE_OPERATORS_INVALID')
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not isinstance(load_pem_public_key(config['public_key'].encode('ascii')), Ed25519PublicKey):
        raise ValueError('UPGRADE_PUBLIC_KEY_INVALID')
    return config


def _upgrade_units(job_id):
    return ('xunjia-upgrade-' + job_id + '.service', 'xunjia-upgrade-apply-' + job_id + '.service')


def _unit_quiescent(prefix, unit):
    from deploy.upgrade_supervisor import unit_status, validate_unit, unit_quiescent
    status = unit_status(unit)
    validate_unit(unit, status, prefix)
    return unit_quiescent(unit, status)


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
            return store.latest([item['job_id'] for item in blockers if item.get('job_id')])
        return store.latest()

    def _settle_download_only(self,store):
        """Called under the operation lock; no download, restore or service action."""
        from .upgrade_barrier import safe_path
        from deploy.upgrade_supervisor import InstallerNotStopped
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
                    if not isinstance(detail,dict):continue
                    # Old launch records have no retry provenance. Once both units are
                    # quiescent, close only a clean pre-download job; never guess its window.
                    unclaimed = (job['state']=='unknown' and job['code']=='UPGRADE_START_NOT_CONFIRMED'
                                 and not job['package_sha256'] and not job['target_build']
                                 and detail.get('phase') in (None,'queued')
                                 and store.get('input:'+job['id']) is None and store.get('launch:'+job['id']) is None)
                    if not unclaimed and (detail.get('phase')!='downloading' or detail.get('rollback')!='not_needed'):continue
                    if job['code']=='UPGRADE_ROLLBACK_FAILED' or store.get('recovery:'+job['id']) is not None:continue
                    stage=safe_path(store.root/'jobs'/job['id'])
                    if stage.exists():
                        if not stage.is_dir() or any(path.name not in ('package.zip','package.zip.partial') or path.is_symlink() for path in stage.iterdir()):continue
                        if unclaimed and any(stage.iterdir()):continue
                    records=safe_path(self.prefix/'deployments')
                    if records.exists() and any(json.loads(path.read_text()).get('upgrade_job')==job['id'] for path in records.glob('*.json')):continue
                    # Recheck both units even when the first one is already active.
                    ended = [_unit_quiescent(self.prefix, unit) for unit in _upgrade_units(job['id'])]
                    if not all(ended):continue
                    # Keep the observed phase and original error. This closes
                    # local installation uncertainty, not remote delivery truth.
                    if unclaimed:
                        code='UPGRADE_LAUNCH_CLOSED_NO_DOWNLOAD'
                        detail.update(phase='failed',rollback='not_needed',health='unverified',
                                      code=job['code'],reconciled='quiescent_before_download')
                    else:
                        code='UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL'
                        detail.update(code=job['code'],reconciled='download_only_no_install')
                    with store.db() as db:
                        db.execute("UPDATE job SET state='failed',code=?,result=?,updated_at=? WHERE id=? AND state=? AND code=? AND result=?",
                            (code,json.dumps(detail),time.time(),job['id'],job['state'],job['code'],job['result']))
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
        operator = config is not None and is_operator(config, owner)
        result['can_operate'] = operator
        if self.prefix is None:
            return result
        if config is not None:
            result.update(enabled=True, can_upgrade=operator)
        store = self.store()
        blockers=self._blockers()
        job = self._selected_job(store,blockers)
        if operator:
            result['blockers']=blockers
            if blockers:
                result['hint']='；'.join((item.get('job_id') or item.get('record') or 'ledger')+': '+item['code'] for item in blockers[:8])
        else:
            if blockers:
                result['hint']='存在待核对的升级任务，请联系升级操作员处理'
        if job and self._legacy_worker_interrupted(job):
            # Read-only projection; a live worker holds the lock. resume() persists it.
            try:
                with store.lock():
                    job = {**job, 'state': 'unknown', 'code': 'UPGRADE_WORKER_INTERRUPTED'}
            except BlockingIOError:
                pass
        if job:
            result['job'] = {k: job[k] for k in ('id', 'state', 'created_at', 'updated_at', 'target_build')}
            detail = json.loads(job['result'])
            if isinstance(detail, dict) and ('phase' in detail or 'rollback' in detail):
                result['job']['detail'] = {key: detail[key] for key in DETAIL_FIELDS if key in detail}
            message = ('目标版本已安装，本次未重复安装或执行健康检查' if job['code'] == 'ALREADY_INSTALLED'
                       else MESSAGES[job['state']])
            message = JOB_MESSAGES.get(job['code'], message)
            result['job']['message'] = message + ((' · ' + job['code']) if job['code'] else '')
            recovery = store.get('recovery:' + job['id'], {})
            request_state = recovery.get('manual_request', {}).get('state')
            result['job']['can_recover'] = bool(result['can_upgrade'] and (
                                               job['state']=='unknown' and job['code'] in (
                                                   RECOVERABLE_CODES | {'UPGRADE_FINALIZATION_UNCONFIRMED'})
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
        inspected = store.get('last_auto_queue_check')
        if inspected and operator:
            result['schedule']['last_queue_check'] = inspected
        if job:result['log_delivery'] = store.get('log_delivery:'+job['id'], {'state':'pending'})
        if job and not operator:
            result['job'].pop('recovery', None)
            result['job'].get('detail', {}).pop('code', None)
            result['job']['message'] = result['job']['message'].split(' · ', 1)[0]
        return result

    def require_evidence_access(self, owner, job_id):
        """Operators read diagnostics; with an unreadable channel only the job's own submitter may."""
        try:
            config = self.configured()
        except (ValueError, OSError, KeyError, TypeError):
            job = self.store().job(job_id)
            if job is None or job['owner'] != owner:
                raise PermissionError('没有查看升级诊断的权限') from None
            return
        require_operator(config, owner, '没有查看升级诊断的权限')

    def _legacy_worker_interrupted(self, job):
        """Without the control service, a killed in-app worker cannot report its own end."""
        return (not (self.prefix / 'control/installed.json').is_file()
                and job['state'] in ACTIVE and time.time() - job['updated_at'] > 90)

    def _settle_legacy_worker(self, store):
        """Called under the operation lock; only the operator can reconcile the result."""
        job = store.latest()
        if job and self._legacy_worker_interrupted(job):
            store.update(job['id'], 'unknown', code='UPGRADE_WORKER_INTERRUPTED')

    def start(self, owner, *, scheduled_day=None):
        require_operator(self.configured(), owner)
        store = self.store()
        try:
            with store.lock():
                config=require_operator(self.configured(), owner)
                if scheduled_day is not None and (store.get('scheduled_day')==scheduled_day
                                                 or store.get('daily:'+scheduled_day)):
                    return self.status(owner)
                from .upgrade_schedule import automatic_allowed
                if scheduled_day is not None and not automatic_allowed(store,config,owner,scheduled_day):
                    return self.status(owner)
                blockers=self._blockers()
                if blockers:
                    raise ValueError('UPGRADE_BLOCKED：'+str(blockers[0].get('job_id') or blockers[0].get('record') or 'ledger')+' '+blockers[0]['code'])
                identity = self._register_job(store,owner,scheduled_day)
                if identity is None:
                    return self.status(owner)
                from .upgrade_diagnostics import event
                event(store, identity, 'queued', 'UPGRADE_QUEUED')
                self._launch_job(store,identity)
        except BlockingIOError:
            raise ValueError('升级或文件清理正在进行，请稍后重试') from None
        return self.status(owner)

    def _register_job(self,store,owner,day):
        from .upgrade_schedule import automatic_allowed
        with store.db() as db:
            # Recheck after acquiring the SQLite writer; even lock acquisition can cross midnight.
            db.execute('BEGIN IMMEDIATE')
            config=self.configured()
            require_operator(config,owner)
            if day is not None and not automatic_allowed(store,config,owner,day):
                return None
            identity=uuid.uuid4().hex
            now=time.time()
            db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                       (identity,'queued',owner,now,now))
            if day is not None:
                set_setting(db,'scheduled_day',day)
                set_setting(db,'daily:'+day,identity)
                set_setting(db,'automatic:'+identity,{'day':day,'queue':config.get('queue'),'site':config.get('site_id')})
        return identity

    def _worker_command(self, identity, paths=None):
        # 新任务和恢复使用同一 unit；启动结果由各自的任务状态机记录。
        python, worker = self.worker_paths() if paths is None else paths
        return ['/usr/bin/systemd-run', '--unit=xunjia-upgrade-' + identity,
                '--property=Type=simple', '--property=UMask=0077',
                '--property=Restart=on-failure', '--property=RestartSec=3',
                '--property=KillMode=control-group', '--property=TimeoutStopSec=20',
                str(python), '-I', '-B', str(worker), '--prefix', str(self.prefix), '--job', identity]

    def _launch_job(self,store,identity,paths=None):
        command = self._worker_command(identity, paths)
        if store.get('launch:'+identity) is None:
            store.set('launch:'+identity,{'attempts':0,'next_at':time.time()+15})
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
        config = require_operator(self.configured(), owner)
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
            config = require_operator(self.configured(), owner)
            manifest,source=verify_package(blob,config['public_key'].encode('ascii'),config['site_id'],current())
            if manifest['target_build']!=current():
                check_release_sequence(store,source)
            with store.db() as db:
                previous=db.execute('SELECT id,state,code FROM job WHERE package_sha256=? ORDER BY rowid LIMIT 1',(digest,)).fetchone()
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
        from .upgrade_automation import schedule_tick
        schedule_tick(self)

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
                self._resume_locked(store, configured, recovery_job, recovery_owner)
        except BlockingIOError:
            if acquired:
                raise
            if recovery_job is not None:
                raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY') from None
            return

    def _resume_locked(self, store, configured, recovery_job, recovery_owner):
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
            require_operator(config, recovery_owner, '没有升级恢复权限')
        self._settle_legacy_worker(store)
        self._settle_download_only(store)
        job = self._resume_target(store, manual_job, recovery_job)
        if job is None:
            return
        action, facts = self._resume_action(store, job, config, recovery_job=recovery_job)
        RESUME_HANDLERS[action](self, store, job, config, facts,
                                recovery_job=recovery_job, recovery_owner=recovery_owner)

    def _resume_target(self, store, manual_job, recovery_job):
        selected=recovery_job or manual_job
        if manual_job and not store.job(manual_job):
            store.reject_recovery(manual_job, 'UPGRADE_RECOVERY_JOB_CHANGED')
            return None
        if selected:
            try:job=store.recovery_target(selected)
            except ValueError:
                if manual_job:store.reject_recovery(manual_job,'UPGRADE_RECOVERY_JOB_CHANGED')
                if recovery_job is not None:raise
                return None
        else:
            job = self._selected_job(store)
        if not job:
            if recovery_job is not None:
                raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
            return None
        if recovery_job is not None and recovery_job != job['id']:
            raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
        return job

    def _resume_action(self, store, job, config, *, recovery_job=None):
        """Classify a selected job without side effects; see RESUME_HANDLERS."""
        if job['state']=='unknown' and job['code']=='UPGRADE_FINALIZATION_UNCONFIRMED':
            return 'finalize', {}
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
        declared_recovery = (recovery.get('state') in ('running', 'pending')
                             and (recovery.get('attempts', 0) > 0 or manual_pending))
        facts = {'legacy_unknown': legacy_unknown, 'recovery': recovery, 'manual': manual,
                 'manual_pending': manual_pending, 'declared_recovery': declared_recovery,
                 'retry_recovery': (job['state'] == 'unknown' and job['code'] in RECOVERABLE_CODES) or declared_recovery,
                 'launch_unknown': (job['state']=='unknown' and job['code']=='UPGRADE_START_NOT_CONFIRMED'
                                    and store.get('launch:'+job['id']) is not None)}
        if manual_pending and not is_operator(config, manual.get('owner')):
            return 'revoked', facts
        if not manual_pending and manual.get('state') == 'rejected' and recovery_job is None:
            # A refused request must not become an automatic retry on
            # the next daemon tick, even with automatic budget left.
            return 'refused', facts
        if recovery_job is not None and not facts['retry_recovery']:
            return 'not_pending', facts
        if job['state'] not in ACTIVE and not (legacy_unknown or facts['retry_recovery'] or facts['launch_unknown']):
            return 'idle', facts
        return 'continue', facts

    def _resume_finalize(self, store, job, config, facts, *, recovery_job, recovery_owner):
        self._recheck_install(store, job, store.root / 'jobs' / job['id'], force=recovery_owner is not None)

    def _resume_revoked(self, store, job, config, facts, **_):
        store.reject_recovery(job['id'], 'UPGRADE_RECOVERY_PERMISSION_REVOKED')

    def _resume_idle(self, store, job, config, facts, **_):
        return

    def _resume_not_pending(self, store, job, config, facts, **_):
        raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')

    def _resume_continue(self, store, job, config, facts, *, recovery_job, recovery_owner):
        recovery, manual, manual_pending = facts['recovery'], facts['manual'], facts['manual_pending']
        legacy_unknown = facts['legacy_unknown']
        unit = 'xunjia-upgrade-' + job['id'] + '.service'
        if not _unit_quiescent(self.prefix, unit):
            if manual_pending:
                store.reject_recovery(job['id'], 'UPGRADE_RECOVERY_BUSY')
            if recovery_job is not None:
                raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
            return
        if facts['declared_recovery'] and (job['state']!='unknown' or recovery['state']=='running'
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
        if (facts['retry_recovery'] and recovery_job is None and not manual_pending
                and recovery.get('attempts', 0) >= 3):
            return
        if legacy_unknown:
            # The legacy worker may write unknown after capsule failure.
            # Persist the handoff before recovery so another reboot can
            # continue an interrupted recovery, never a fresh download.
            with store.db() as db:
                db.execute("UPDATE job SET state='installing',updated_at=? WHERE id=?", (time.time(), job['id']))
                set_setting(db, 'recovery_attempted:' + job['id'], True)
            job['state'] = 'installing'
        if job['state'] != 'queued' and not facts['launch_unknown']:
            from deploy.remote_upgrade import recover_interrupted
            stage = private_directory(store.root / 'jobs' / job['id'])
            if manual_pending:
                recover_interrupted(store, self.prefix, job, stage, recovery_owner=manual['owner'])
            else:
                recover_interrupted(store, self.prefix, job, stage)
            return
        self._resume_queued(store, job, config)

    def _recheck_install(self, store, job, stage, *, force):
        """A completion receipt grants only a read-only check, even on manual retry."""
        key='final_check:'+job['id']
        retry=store.get(key,{})
        attempts=retry.get('attempts',0)
        now=time.time()
        if not force and (attempts>=3 or now<retry.get('next_at',0)):
            return
        if not all(_unit_quiescent(self.prefix, unit) for unit in _upgrade_units(job['id'])):
            if force:
                raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
            return
        from deploy.remote_upgrade import _reconcile_verified_install
        store.set(key, {'attempts':min(attempts+1,3),'next_at':now+30*2**min(attempts,2)})
        _reconcile_verified_install(store,self.prefix,job,stage)

    def _resume_queued(self, store, job, config):
        from .upgrade_schedule import automatic_job_allowed
        from .upgrade_diagnostics import event
        identity=job['id']
        if not automatic_job_allowed(store,identity,config,job['owner']):
            store.update(identity,'failed',code='UPGRADE_SCHEDULE_EXPIRED')
            return
        retry=store.get('launch:'+identity,{})
        now=time.time()
        if now < max(retry.get('next_at',0),store.get('query_retry:'+identity,{}).get('next_at',0)):
            return
        attempts=retry.get('attempts',0)
        if attempts>=4:
            # The exact unit is quiescent and the worker did not enter downloading.
            store.update(identity,'failed',code='UPGRADE_LAUNCH_RETRY_EXHAUSTED')
            event(store,identity,'failed','UPGRADE_LAUNCH_RETRY_EXHAUSTED')
            return
        store.set('launch:'+identity,{'attempts':attempts+1,'next_at':now+15*(2**attempts)})
        self._launch_job(store,identity)

    def recover(self, owner, job_id):
        require_operator(self.configured(), owner, '没有升级恢复权限')
        store = self.store()
        try:
            with store.lock(timeout=2):
                require_operator(self.configured(), owner, '没有升级恢复权限')
                job = store.recovery_target(job_id)
                if not job:
                    raise ValueError('UPGRADE_RECOVERY_JOB_CHANGED')
                recovery = store.get('recovery:' + job_id, {})
                if job['state']=='unknown' and job['code']=='UPGRADE_FINALIZATION_UNCONFIRMED':
                    self._recheck_install(store,job,store.root/'jobs'/job_id,force=True)
                elif not (job['state']=='unknown' and job['code'] in RECOVERABLE_CODES
                        or recovery.get('state') in ('pending','running')):
                    raise ValueError('UPGRADE_RECOVERY_NOT_PENDING')
                # An unconfirmed installer stop is retried by the recovery itself;
                # the originating worker must still be proven ended.
                elif not all(_unit_quiescent(self.prefix, unit) for unit in
                             (_upgrade_units(job_id)[:1] if installer_unconfirmed(job) else _upgrade_units(job_id))):
                    raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY')
                elif recovery.get('manual_request', {}).get('state') not in ('pending', 'running'):
                    recovery['manual_request'] = {'owner': owner, 'state': 'pending', 'requested_at': time.time()}
                    if installer_unconfirmed(job):
                        recovery.setdefault('original_code', job['code'])
                    with store.db() as db:
                        db.execute('BEGIN IMMEDIATE')
                        db.execute("UPDATE job SET state='unknown',code='UPGRADE_ROLLBACK_FAILED',updated_at=? WHERE id=?",
                                   (time.time(),job_id))
                        set_setting(db, 'recovery:' + job_id, recovery)
                        set_setting(db, 'manual_recovery_job', job_id)
        except BlockingIOError:
            raise RecoveryBusyError('UPGRADE_RECOVERY_BUSY') from None
        return self.status(owner)

    def maintain(self):
        if self.prefix is None or not (self.prefix / 'config/upgrade-channel.json').is_file():
            return
        store = None
        try:
            self.configured()
            from .upgrade_retention import prune_artifacts
            store = self.store()
            if not self._blockers():
                prune_artifacts(store, self.prefix)
        except BlockingIOError:
            return
        except Exception as exc:
            if store is not None:
                store.set('retention', {'days': 30, 'last_run': time.time(), 'removed': 0,
                    'blocked': 1, 'code': type(exc).__name__, 'hint': '文件清理未完成，请查看运行诊断'})
            raise



# Classified resume state -> handler. 'refused' and 'idle' deliberately do nothing.
RESUME_HANDLERS = {
    'finalize': UpgradeControl._resume_finalize,
    'revoked': UpgradeControl._resume_revoked,
    'refused': UpgradeControl._resume_idle,
    'not_pending': UpgradeControl._resume_not_pending,
    'idle': UpgradeControl._resume_idle,
    'continue': UpgradeControl._resume_continue,
}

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
        control.require_evidence_access(request.state.user.user_id, job_id)
        return {'ok': True, 'data': snapshot(control.store(), job_id)}

    @router.get('/{job_id}/log')
    def download_log(request: Request, job_id: str):
        from .upgrade_diagnostics import log_text
        from fastapi.responses import Response
        if control.prefix is None:raise ValueError('MANAGED_INSTALL_REQUIRED')
        control.require_evidence_access(request.state.user.user_id, job_id)
        body = log_text(control.store(), job_id)
        return Response(body, media_type='text/plain', headers={
            'Content-Disposition': 'attachment; filename="xunjia-upgrade-' + job_id + '.txt"',
            'Cache-Control': 'no-store'})
    return router
