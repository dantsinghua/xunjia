"""Persistent public upgrade diagnostics; raw subprocess output stays private."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import quote


REDACTED = '[REDACTED]'
LOG_LIMIT = 64 * 1024
_SECRET_KEY = re.compile(
    r'password|passwd|pwd|token|secret|cookie|authorization|credential|'
    r'(?:^|[_-])sid(?:$|[_-])|(?:api|app|private|access|auth)[_-]?key', re.I)
_PAIR = re.compile(
    r'''(?ix)(["']?[\w.-]*(?:password|passwd|pwd|token|secret|cookie|authorization|credential|sid|(?:api|app)[_-]?key|private[_-]?key)[\w.-]*["']?\s*[:=]\s*)'''
    r'''(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\r\n,;}]+)''')
_PRIVATE_KEY = re.compile(
    r'-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----.*?'
    r'(?:-----END (?:[A-Z0-9 ]* )?PRIVATE KEY-----|\Z)', re.S)
_DSN = re.compile(r'([A-Za-z][A-Za-z0-9+.-]*://)[^\s/<>"\']*:[^\s/<>"\']*@')
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
_JOB_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
_META = frozenset({
    'phase', 'stage', 'status', 'code', 'build_id', 'target_build', 'previous_build',
    'current_build', 'version', 'target_version', 'previous_version', 'package_sha256',
    'sha256', 'hash', 'exit_code', 'returncode', 'rollback', 'rollback_status',
    'rollback_attempted', 'rollback_succeeded', 'health', 'healthy', 'health_status',
    'service_active', 'ready', 'live', 'applied', 'changed', 'restored', 'error_type',
})
_MESSAGES = {
    'queued': '升级任务已提交', 'downloading': '正在同步升级包',
    'verifying': '正在校验签名和版本', 'preflight': '正在检查安装条件',
    'installing': '正在安装升级', 'checking': '正在检查服务状态',
    'health': '正在检查服务健康状态', 'health_check': '正在检查服务健康状态',
    'rollback': '正在恢复升级前版本', 'rolling_back': '正在恢复升级前版本',
    'rollback_check': '正在检查回滚后的服务状态',
    'succeeded': '升级完成', 'failed': '升级未完成，请查看错误码',
    'unknown': '升级结果待核对', 'empty': '暂无待同步的升级包',
    'recovery': '正在核对中断任务', 'reconciling': '正在核对中断任务',
    'preparing': '正在准备新版本，旧版继续运行', 'prepared': '新版本准备完成',
    'switching': '正在切换版本', 'restarting': '正在重启服务',
}
_PHASES = frozenset(_MESSAGES)
_ERROR_TYPES = ('HTTPError', 'URLError', 'TimeoutError', 'PermissionError', 'FileNotFoundError',
                'OSError', 'ValueError', 'RuntimeError', 'Exception')
_CODES = {
    'CONFIG_CHANGED_DURING_UPGRADE': '升级期间检测到配置变化；请核对变化路径',
    'CONFIG_CHANGED_DURING_CHECK': '升级检查期间配置发生变化',
    'CONFIG_CHANGED_BEFORE_MIGRATION': '迁移前配置发生变化',
    'CONFIG_CHANGED_BEFORE_QA_MIGRATION': '迁移前配置发生变化',
    'CONFIG_CHANGED_DURING_PREPARATION': '准备版本期间配置发生变化',
    'RECOVERY_CONFIG_CHANGED': '旧版恢复确认被配置差异阻止；此码不代表业务服务已停止',
    'INSTITUTION_CONFIG_RECOVERY_REQUIRED': '机构配置事务尚未完成；未开始升级，请先完成配置恢复',
    'UPGRADE_FAILED_OLD_VERSION_HEALTHY': '升级未完成，旧版仍正常运行',
    'INSTALLER_TIMEOUT': '安装超时，已停止本次安装进程',
    'INSTALLER_START_FAILED': '安装任务启动失败',
    'INSTALLER_STOP_NOT_CONFIRMED': '未能确认安装进程已停止，已暂停恢复以避免冲突',
    'ALREADY_INSTALLED': '目标版本已安装，本次未重复安装',
    'NO_INTACT_SUPPORTED_BASE_BUNDLE': '未找到完整的升级基线，未执行安装',
    'NO_INTACT_CURRENT_BASE_BUNDLE': '未找到完整的当前基线，未执行安装',
    'INSTALLED_BUILD_NOT_SUPPORTED': '升级包不支持当前版本，未执行安装',
    'UPGRADE_ROLLBACK_SUCCEEDED': '升级失败，已恢复升级前版本并通过健康检查',
    'UPGRADE_ROLLBACK_FAILED': '升级失败，自动恢复未通过检查，请联系技术支持',
    'UPGRADE_WORKER_INTERRUPTED': '升级进程中断，正在核对结果',
    'UPGRADE_FINALIZATION_UNCONFIRMED': '安装完成记录待核对，将复查安装回执和当前运行版本',
    'CONFIG_PERMISSIONS': '本地配置文件权限不符合要求',
}
# Fixed migration producer codes; never infer codes from subprocess text.
_QA_HISTORY_CODES = frozenset({
    'QA_HISTORY_BACKUP_PATH_INVALID',
    'QA_HISTORY_BACKUP_VERIFICATION_FAILED',
    'QA_HISTORY_BASELINE_CONFLICT',
    'QA_HISTORY_COLUMNS_INCOMPATIBLE',
    'QA_HISTORY_COLUMN_INCOMPATIBLE',
    'QA_HISTORY_DATABASE_IDENTITY_MISMATCH',
    'QA_HISTORY_DDL_OUTCOME_UNKNOWN',
    'QA_HISTORY_DDL_PERMISSION_DENIED',
    'QA_HISTORY_DDL_REQUIRES_DBA_RECONCILIATION',
    'QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY',
    'QA_HISTORY_IMPORT_COUNT_MISMATCH',
    'QA_HISTORY_INDEX_INCOMPATIBLE',
    'QA_HISTORY_JOURNAL_IDENTITY_MISMATCH',
    'QA_HISTORY_JOURNAL_PATH_INVALID',
    'QA_HISTORY_JOURNAL_PERMISSIONS',
    'QA_HISTORY_MIGRATION_FAILED_VERIFY_CONNECT_CREATE_AND_WRITE_PRIVILEGES',
    'QA_HISTORY_PARTIAL_INDEX_FORBIDDEN',
    'QA_HISTORY_PREVIOUS_IMPORT_IDENTITY_CHANGED',
    'QA_HISTORY_SCHEMA_SOURCE_INVALID',
    'QA_HISTORY_SOURCE_PREFIX_MISMATCH',
    'QA_HISTORY_SQLITE_COLUMNS_INCOMPATIBLE',
    'QA_HISTORY_SQLITE_DUPLICATE_REQUEST',
    'QA_HISTORY_SQLITE_IDENTITY_INVALID',
    'QA_HISTORY_SQLITE_IMPORT_ORPHAN',
    'QA_HISTORY_SQLITE_INTEGRITY_FAILED',
    'QA_HISTORY_SQLITE_META_UNRECOGNIZED',
    'QA_HISTORY_SQLITE_OWNER_MISMATCH',
    'QA_HISTORY_SQLITE_SCHEMA_UNRECOGNIZED',
    'QA_HISTORY_SQLITE_SOURCE_UNSAFE',
    'QA_HISTORY_SQLITE_TARGET_CONFLICT',
    'QA_HISTORY_SQLITE_TEXT_INVALID',
    'QA_HISTORY_SQLITE_TIMESTAMP_INVALID',
    'QA_HISTORY_SQLITE_TURN_INVALID',
    'QA_HISTORY_TABLE_INCOMPATIBLE',
    'QA_HISTORY_TABLE_NOT_CREATED',
    'QA_HISTORY_TABLE_OUTSIDE_MIGRATION',
})
_CODES.update(dict.fromkeys(_QA_HISTORY_CODES, '问答历史迁移检查未通过'))
_CODES.update(dict.fromkeys({
    'PHYSICAL_INDEX_DATABASE_IDENTITY_MISMATCH', 'PHYSICAL_INDEX_EXISTING_THREAD_TABLE_REQUIRED',
    'PHYSICAL_INDEX_JOURNAL_PATH_INVALID', 'PHYSICAL_INDEX_JOURNAL_IDENTITY_MISMATCH',
    'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION',
    'PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST', 'PHYSICAL_INDEX_DATABASE_CHECK_FAILED',
    'PHYSICAL_THREAD_INDEX_INCOMPATIBLE', 'PHYSICAL_THREAD_INDEX_NOT_READY',
}, '物理会话索引迁移检查未通过'))
_CODES.update({
    'UPGRADE_NOTICE_PUBLISH_DEFERRED': '结果通知暂未发布，将在下次巡检重试',
    'UPGRADE_LOG_DELIVERY_DEFERRED': '诊断日志回传暂未完成，将在下次巡检重试',
    'UPGRADE_PROGRESS_REPORT_FAILED': '安装进度记录失败，不影响安装进程',
    'UPGRADE_LOG_RETURN_ARM_FAILED': '诊断日志回传未能预先登记，将由升级控制服务补传',
    'UPGRADE_RECOVERY_DIAGNOSTIC_FAILED': '恢复诊断记录失败，请查看控制服务状态',
    'UPGRADE_DOWNGRADE_REJECTED': '升级包发布序号不高于已安装序号，已拒绝以防降级',
    'UPGRADE_SEQUENCE_REQUIRED': '已启用防降级序号后不再接受无序号的升级包',
    'QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY': '建表语句超时后已确认完成，可直接重试升级',
    'REVIEW_QUARANTINE_TABLE_INCOMPATIBLE': '隔离表结构与版本不符，请核对列、主键和唯一索引',
    'REVIEW_SCHEMA_NOT_READY': '入站隔离表或评审索引尚未就绪，未切换版本',
    'REVIEW_INDEX_INCOMPATIBLE': '数据库中已有同名但列不同的评审索引，请联系 DBA 核对',
    'QUOTE_INDEX_INCOMPATIBLE': '行情库已有同名但列不同的索引，请联系 DBA 核对',
    'QUOTE_INDEX_COLUMNS_MISSING': '行情表缺少建索引所需的列，请核对行情表结构',
    'QUOTE_INDEX_NOT_READY': '行情库索引尚未就绪，未切换版本',
    'INSUFFICIENT_DISK_SPACE': '磁盘可用空间不足，未开始安装',
    'ROLLBACK_BELOW_MINIMUM_VERSION': '上一版本不在本版声明的可回退范围内，已拒绝回退',
    'BUNDLE_SIGNATURE_REQUIRED': '现场已配置发布签名锚点，未签名的安装包被拒绝',
    'BUNDLE_SIGNATURE_INVALID': '安装包签名校验失败，未执行安装',
    'RELEASE_SEQUENCE_INVALID': '升级包发布序号无效，未执行安装',
    'CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS': '业务库名必须为 xunjia_business',
    'CONTROL_ACTIVATION_JOURNAL_INVALID': '升级控制服务激活记录损坏，已保持当前控制服务',
    'CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED': '升级包更换控制引导文件但未获授权，已拒绝',
})
_CODES['UPGRADE_PYMYSQL_REQUIRED']='升级解释器缺少数据库驱动'
_CODES['UPGRADE_EXECUTION_PYTHON312_REQUIRED']='升级需要使用已安装的 Python 3.12 环境'
for _kind in _ERROR_TYPES:
    _CODES['INCREMENTAL_FAILED_' + _kind.upper()] = '安装检查异常类型：' + _kind


def redact(text, secrets=()):
    """Defense in depth for known secrets and common credential representations."""
    text = str(text)
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = re.sub(r'(?im)^\s*(?:authorization|proxy-authorization|cookie|set-cookie)\s*:.*$',
                  REDACTED, text)
    text = _DSN.sub(lambda m: m[1] + REDACTED + '@', text)
    text = _PAIR.sub(lambda m: m[1] + REDACTED, text)
    text = re.sub(r'(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9+/_.=~-]+', REDACTED, text)
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, REDACTED)
    return text


def _read_file(path, limit, *, private=False, tail=False):
    """Open every component without following symlinks, including parent folders."""
    path = Path(path).absolute()
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory)
            os.close(directory)
            directory = following
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (private and info.st_mode & 0o077):
                raise ValueError('UNSAFE_DIAGNOSTIC_FILE')
            if info.st_size > limit:
                if not tail:
                    raise ValueError('DIAGNOSTIC_FILE_TOO_LARGE')
                stream.seek(info.st_size - limit)
            data = stream.read(limit)
            # A truncated first line may have lost its credential label.
            if tail and info.st_size > limit:
                data = data.partition(b'\n')[2]
            return data.decode('utf-8', errors='replace')
    finally:
        os.close(directory)


def _secrets(store):
    """Only inspect bounded protected config files inside the installation prefix."""
    root = Path(store.root)
    if root.name != 'upgrade' or root.parent.name != 'state':
        return ()
    config = root.parent.parent / 'config'
    if config.is_symlink() or config.resolve() != config:
        return ()
    values = set()

    def collect(value, sensitive=False, depth=0):
        if depth > 12:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                collect(item, sensitive or bool(_SECRET_KEY.search(str(key))), depth + 1)
        elif isinstance(value, list):
            for item in value:
                collect(item, sensitive, depth + 1)
        elif isinstance(value, str) and sensitive and value:
            values.update((value, quote(value, safe=''), json.dumps(value)[1:-1]))

    try:
        names = sorted(p.name for p in config.iterdir()
                       if p.name == 'xunjia.env' or p.suffix in ('.json', '.yaml', '.yml'))[:64]
    except OSError:
        return ()
    for name in names:
        try:
            content = _read_file(config / name, 256 * 1024, private=True)
            if name == 'xunjia.env':
                for line in content.splitlines():
                    key, separator, value = line.removeprefix('export ').partition('=')
                    if separator and _SECRET_KEY.search(key.strip()):
                        collect(value.strip().strip('\"\''), True)
            elif name.endswith('.json'):
                collect(json.loads(content))
            else:
                import yaml
                collect(yaml.safe_load(content))
        except Exception:
            # Invalid private configuration must never be reflected in diagnostics.
            continue
    return tuple(values)


def _metadata(value, secrets, depth=0):
    if depth > 4 or not isinstance(value, dict):
        return {}
    result = {}
    for key in sorted(_META.intersection(value)):
        item = value[key]
        if key == 'error_type' and item not in _ERROR_TYPES:
            continue
        if item is None or isinstance(item, bool):
            result[key] = item
        elif isinstance(item, int) and -(2 ** 63) <= item < 2 ** 63:
            result[key] = item
        elif isinstance(item, float) and math.isfinite(item):
            result[key] = item
        elif isinstance(item, dict):
            result[key] = _metadata(item, secrets, depth + 1)
        elif isinstance(item, str) and _IDENTIFIER.fullmatch(item):
            result[key] = redact(item, secrets)
    return result


def _code(value, secrets):
    if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}', value):
        return redact(value, secrets)
    return 'UPGRADE_DIAGNOSTIC_RECORDED'


def _config_change_metadata(value, secrets):
    if not isinstance(value,dict) or set(value)!={'entries','total','omitted'}:return None
    rows=value['entries'];total=value['total'];omitted=value['omitted']
    if (not isinstance(rows,list) or len(rows)>50 or type(total) is not int or not 0<=total<=1000000
            or type(omitted) is not int or omitted<0 or total!=len(rows)+omitted):return None
    result=[]
    for row in rows:
        if not isinstance(row,dict) or set(row)!={'path','change','fields'}:continue
        name=row['path'];fields=row['fields']
        if not isinstance(name,str) or not name or len(name)>240:continue
        path=Path(name)
        if (path.is_absolute() or path.as_posix()!=name or '..' in path.parts or '\\' in name or ':' in name
                or any(ord(char)<32 or ord(char)==127 for char in name)):continue
        if row['change'] not in ('added','removed','changed'):continue
        if not isinstance(fields,list) or len(fields)>3 or any(field not in ('content','permissions','link') for field in fields):continue
        result.append({'path':redact(name,secrets),'change':row['change'],'fields':fields})
    return {'entries':result,'total':total,'omitted':total-len(result)}


def _log_metadata(value, secrets):
    """Untrusted subprocess JSON has no authority to name arbitrary public text."""
    clean = _metadata(value, secrets)
    result = {}
    states = _PHASES | {'ready','unverified','restored','not_needed','running','complete',
                       'CHECK_PASSED_NO_SERVICE_CHANGES','UPGRADE_APPLIED_LOCAL_CHECKS_PASSED'}
    hashes = {'build_id','target_build','previous_build','current_build','package_sha256','sha256','hash'}
    for key,item in clean.items():
        if key=='code':
            if isinstance(item,str) and item in _CODES:result[key]=item
        elif key=='error_type':result[key]=item
        elif key in hashes:
            if isinstance(item,str) and re.fullmatch('[0-9a-f]{64}',item):result[key]=item
        elif key in ('version','target_version','previous_version'):
            if isinstance(item,str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,3}',item):result[key]=item
        elif isinstance(item,bool) or key in ('exit_code','returncode') and type(item) is int:
            result[key]=item
        elif isinstance(item,str) and item in states:result[key]=item
    if isinstance(value,dict):
        changes=_config_change_metadata(value.get('config_changes'),secrets)
        if changes is not None:result['config_changes']=changes
    return result


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS upgrade_event(
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
        at REAL NOT NULL, phase TEXT NOT NULL, code TEXT NOT NULL,
        message TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}')''')
    db.execute('CREATE INDEX IF NOT EXISTS upgrade_event_job ON upgrade_event(job_id,id)')


def _validate_job(job_id):
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ValueError('INVALID_JOB')


def _public_event(job_id, phase, code, details, secrets, *, at=None):
    """写入与回读经过相同的公开阶段、消息和结构化字段筛选。"""
    phase = phase if phase in _PHASES else 'unknown'
    code = _code(code, secrets)
    return {'job_id': job_id, 'at': time.time() if at is None else at, 'phase': phase, 'code': code,
            'message': _CODES.get(code, _MESSAGES[phase]), 'details': _metadata(details, secrets)}


def _append_event(db, safe):
    job_id=safe['job_id']
    if db.execute('SELECT id FROM job WHERE id=?',(job_id,)).fetchone() is None:
        raise ValueError('UPGRADE_JOB_NOT_FOUND')
    _schema(db)
    cursor=db.execute('INSERT INTO upgrade_event(job_id,at,phase,code,message,details) VALUES(?,?,?,?,?,?)',
        (job_id,safe['at'],safe['phase'],safe['code'],safe['message'],json.dumps(safe['details'],ensure_ascii=False)))
    safe['id']=cursor.lastrowid
    return safe


def event(store, job_id, phase, code, message='', **details):
    """Append one safe event. Free-form messages/stderr are deliberately not persisted."""
    _validate_job(job_id)
    safe=_public_event(job_id,phase,code,details,_secrets(store))
    with store.db() as db:
        return _append_event(db,safe)


def error_kind(exc):
    return next((cls.__name__ for cls in type(exc).__mro__ if cls.__name__ in _ERROR_TYPES), 'Exception')


def record_exception(store, job_id, phase, code, exc):
    """Best-effort event for a deliberately tolerated failure; never raises."""
    try:
        event(store, job_id, phase, code, error_type=error_kind(exc))
    except Exception:
        return False
    return True


def publish_terminal_notice(store, job_id):
    """Finish the diagnostic side of an already committed outcome, at most once."""
    key='terminal_notice:'+job_id
    notice=store.get(key)
    if notice is None:
        return
    safe=_public_event(job_id,notice['phase'],notice['code'],notice['details'],_secrets(store),at=notice['at'])
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT value FROM setting WHERE key=?',(key,)).fetchone()
        if row is not None and json.loads(row[0])==notice:
            _append_event(db,safe)
            db.execute('DELETE FROM setting WHERE key=?',(key,))


def try_terminal_notice(store, job_id):
    """The report writer retries persisted notices after a diagnostic write failure."""
    try:
        publish_terminal_notice(store, job_id)
    except Exception:
        import logging
        logging.getLogger(__name__).warning('Upgrade terminal event deferred for job %s', job_id)


def _object(value):
    try:
        result = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def snapshot(store, job_id):
    """Return the public job summary and chronological events, without owner data."""
    _validate_job(job_id)
    secrets = _secrets(store)
    with store.db() as db:
        row = db.execute('SELECT * FROM job WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise ValueError('UPGRADE_JOB_NOT_FOUND')
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_event'").fetchone()
        rows = db.execute('SELECT * FROM upgrade_event WHERE job_id=? ORDER BY id',
                          (job_id,)).fetchall() if exists else []
    row = dict(row)
    job = {key: row[key] for key in ('id', 'created_at', 'updated_at')}
    job['state'] = row['state'] if row['state'] in _PHASES else 'unknown'
    job['code'] = _code(row['code'], secrets) if row['code'] else ''
    job.update(_metadata({k: row[k] for k in ('target_build', 'package_sha256')}, secrets))
    job['result'] = _metadata(_object(row['result']), secrets)
    events = [{'id': row['id'], **_public_event(job_id, row['phase'], row['code'],
                                               _object(row['details']), secrets, at=row['at'])} for row in rows]
    return {'job': job, 'events': events}


def log_text(store, job_id):
    """Downloadable event report plus safe structured summaries of fixed log tails."""
    data = snapshot(store, job_id)
    secrets = _secrets(store)
    lines = ['升级诊断（已脱敏）', json.dumps(data, ensure_ascii=False, indent=2)]
    for name in ('check.log', 'apply.log'):
        try:
            text = _read_file(Path(store.root) / 'jobs' / job_id / name, LOG_LIMIT, tail=True)
        except (OSError, ValueError):
            continue
        lines.append('\n' + name + '（仅展示结构化摘要，最多读取末尾 64 KiB）')
        safe_lines = []
        # Arbitrary output cannot be proven credential-free. Only publish known
        # codes and allowlisted JSON metadata; redact() is additional protection.
        for line in text.splitlines():
            stripped = line.strip()
            if stripped in _CODES:
                safe_lines.append(stripped + ': ' + _CODES[stripped])
            else:
                metadata = _log_metadata(_object(stripped), secrets)
                if metadata:
                    safe_lines.append(json.dumps(metadata, ensure_ascii=False))
        lines.extend(safe_lines or ['原始输出已隐藏，请参考上述阶段和错误码。'])
    return redact('\n'.join(lines) + '\n', secrets)
