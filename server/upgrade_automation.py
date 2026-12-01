"""Shanghai-midnight upgrade trigger and durable diagnostic return queue."""
import json
from pathlib import Path
import time
from .upgrade_schedule import midnight_day

LOG_QUEUE='xjup_158_logs'
SYSTEM_OWNER='system'
DEFAULT_SCHEDULE={'enabled':True,'owner':SYSTEM_OWNER}


def schedule_settings(store):
    return store.get('schedule', DEFAULT_SCHEDULE)


def schedule(store):
    value=schedule_settings(store)
    return {'enabled':isinstance(value,dict) and value.get('enabled') is True,
            'time':'00:00','timezone':'Asia/Shanghai','last_day':store.get('scheduled_day',''),'log_queue':LOG_QUEUE}


def migrate_schedule_defaults(store):
    """Restore the midnight default, retaining every operator's deliberate choice."""
    from .upgrade_control import set_setting
    key='migration:schedule-default-v3'
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM setting WHERE key=?',(key,)).fetchone():
            return
        row=db.execute("SELECT value FROM setting WHERE key='schedule'").fetchone()
        v2=db.execute("SELECT value FROM setting WHERE key='migration:schedule-default-v2'").fetchone()
        auto_disabled=(v2 and json.loads(v2[0]).get('reason')=='automatic_upgrade_requires_operator_opt_in'
                       and row and json.loads(row[0])=={'enabled':False,'owner':SYSTEM_OWNER})
        if row is None or auto_disabled:
            set_setting(db,'schedule',DEFAULT_SCHEDULE)
        set_setting(db,key,{'applied':True,'at':time.time(),'reason':'midnight_enabled_by_default'})


def save_schedule(control,owner,body):
    from .upgrade_control import require_operator, set_setting
    require_operator(control.configured(), owner, '没有升级配置权限')
    if not isinstance(body,dict) or set(body)!={'enabled'} or type(body['enabled']) is not bool:
        raise ValueError('自动升级配置仅接受enabled布尔值')
    store=control.store()
    with store.lock():
        require_operator(control.configured(), owner, '没有升级配置权限')
        with store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            set_setting(db,'schedule',{'enabled':body['enabled'],'owner':owner})
            # Even a preference saved before daemon startup takes precedence over migration.
            db.execute('INSERT OR IGNORE INTO setting(key,value) VALUES(?,?)',
                       ('migration:schedule-default-v3',json.dumps({'applied':True,'at':time.time(),'reason':'operator_choice'})))
    return schedule(store)


def upload_log(prefix,job_id):
    from .upgrade_control import UpgradeStore
    from .upgrade_log_outbox import freeze_report, claim, finish, delivery_status
    from .upgrade_config_io import institution_config_path
    from relay.file_gateway import GatewayAuth,FileGatewayError
    from relay.file_gateway_connection import connection_client,resolve_tls_files,protected_auth_path
    from deploy.common import read_env,effective_env
    prefix=Path(prefix);store=UpgradeStore(prefix/'state/upgrade')
    with store.db() as db:
        row=db.execute('SELECT state,code FROM job WHERE id=?',(job_id,)).fetchone()
    if row is None or row[0] not in ('succeeded','failed','unknown'):return {'state':'pending'}
    if row[1]=='UPGRADE_OPERATOR_REVOKED':return {'state':'not_authorized'}
    generation=freeze_report(store,job_id)
    if generation is None:return {'state':'pending'}
    record,raw=claim(store,job_id,generation,LOG_QUEUE)
    if raw is None:return delivery_status(record)
    digest=record['sha256']
    attempted=False
    try:
        env=effective_env(read_env(prefix/'config/xunjia.env'),prefix,prefix/'app')
        path=institution_config_path(env.get('XUNJIA_INSTITUTION_CONFIG',''),env.get('XUNJIA_STATE_DIR',''))
        config=resolve_tls_files(json.loads(path.read_text()),path.parent)
        auth=GatewayAuth.from_file(protected_auth_path(path,config['auth_file']))
        from relay.site_egress import client_gateway
        with client_gateway(env.get('XUNJIA_EGRESS_GATEWAY','')):
            client=connection_client(config,auth,path=LOG_QUEUE)
        attempted=True
        client.upload('xj-upgrade-'+job_id+'-'+digest[:8]+'.txt',raw)
        record['state']='uploaded'
    except FileGatewayError as exc:
        record['state']='unknown' if exc.ambiguous else 'failed'
        record['code']=exc.code
    except Exception:
        record['state']='unknown' if attempted else 'failed';record['code']='LOG_UPLOAD_NOT_CONFIRMED'
    finish(store,job_id,record)
    return delivery_status(record)


def schedule_tick(control,now=None):
    if control.prefix is None or not (control.prefix/'config/upgrade-channel.json').is_file():return
    store=control.store();settings=schedule(store)
    day=midnight_day(now)
    # A boot or manual enable during business hours must not trigger an upgrade.
    if settings['enabled'] and day is not None:
        if settings['last_day']!=day:
            config=control.configured()
            owner=store.get('schedule',{}).get('owner',SYSTEM_OWNER)
            from .upgrade_control import is_operator
            if is_operator(config, owner):
                try:control.start(owner,scheduled_day=day)
                except (ValueError,PermissionError,BlockingIOError) as exc:
                    # Recheck under the lock on the next tick.
                    store.set('last_schedule_error',{'day':day,'at':time.time(),'error_type':type(exc).__name__})
        else:
            # A failed read-only queue query can resume the original job in its window.
            identity=store.get('daily:'+day)
            job=store.job(identity) if identity else None
            if job and job['state']=='queued' and job['code']=='UPGRADE_PENDING_RETRY':
                control.resume()


def scan_logs(control):
    if control.prefix is None or not (control.prefix/'config/upgrade-channel.json').is_file():return
    from .upgrade_diagnostics import publish_terminal_notice, record_exception
    store=control.store()
    # Empty outcomes have no upload, but their terminal events still need crash recovery.
    cursor=store.get('notice_scan_cursor','')
    query="SELECT key FROM setting WHERE key GLOB 'terminal_notice:*' AND key>? ORDER BY key LIMIT 5"
    with store.db() as db:
        notices=db.execute(query,(cursor,)).fetchall() or db.execute(query,('',)).fetchall()
    for notice in notices:
        key=notice[0]
        identity=key.removeprefix('terminal_notice:')
        try:publish_terminal_notice(store,identity)
        except Exception as exc:
            # The durable intent remains; do not starve later notices.
            record_exception(store,identity,'checking','UPGRADE_NOTICE_PUBLISH_DEFERRED',exc)
        finally:store.set('notice_scan_cursor',key)
    with store.db() as db:
        cursor=store.get('log_scan_cursor',0)
        jobs=db.execute("SELECT rowid AS position,id FROM job WHERE state IN ('succeeded','failed','unknown') AND rowid>? ORDER BY rowid LIMIT 5",(cursor,)).fetchall()
        if not jobs:
            jobs=db.execute("SELECT rowid AS position,id FROM job WHERE state IN ('succeeded','failed','unknown') ORDER BY rowid LIMIT 5").fetchall()
    for job in jobs:
        try:upload_log(control.prefix,job['id'])
        except Exception as exc:
            # Log delivery never takes the business service down.
            record_exception(store,job['id'],'checking','UPGRADE_LOG_DELIVERY_DEFERRED',exc)
        finally:store.set('log_scan_cursor',job['position'])


def tick(control,now=None):
    schedule_tick(control,now)
    scan_logs(control)
