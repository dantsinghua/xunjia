"""Daily Shanghai-time upgrade trigger and durable diagnostic return queue."""
import json
from pathlib import Path
import time
from .upgrade_schedule import SCHEDULE_HOUR, scheduled_day, schedule_settings

LOG_QUEUE='xjup_158_logs'


def schedule(store):
    saved = schedule_settings(store)
    status = {'enabled':bool(saved and saved['enabled']), 'time':f'{SCHEDULE_HOUR:02}:00', 'timezone':'Asia/Shanghai',
              'last_day':store.get('scheduled_day',''), 'log_queue':LOG_QUEUE}
    if saved is None:
        status['code']='UPGRADE_SCHEDULE_INVALID'
    return status


def save_schedule(control, owner, body):
    from .upgrade_control import require_operator
    if not isinstance(body,dict) or set(body)!={'enabled'} or type(body['enabled']) is not bool:
        raise ValueError('自动升级配置仅接受enabled布尔值')
    require_operator(control.configured(),owner,'没有升级配置权限')
    store=control.store()
    with store.lock():
        require_operator(control.configured(),owner,'没有升级配置权限')
        store.set('schedule',{'enabled':body['enabled'],'owner':owner})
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


def schedule_tick(control, now=None):
    day=scheduled_day(now)
    if day is None or control.prefix is None or not (control.prefix/'config/upgrade-channel.json').is_file():
        return
    store=control.store()
    saved=schedule_settings(store)
    if not saved or not saved['enabled']:
        return
    if store.get('scheduled_day')!=day:
        from .upgrade_control import is_operator
        if is_operator(control.configured(),saved['owner']):
            try:
                control.start(saved['owner'],scheduled_day=day)
            except (ValueError,PermissionError,BlockingIOError) as exc:
                store.set('last_schedule_error',{'day':day,'at':time.time(),'error_type':type(exc).__name__})
    else:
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
