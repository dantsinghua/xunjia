"""Explicit Innodealing control. Public prices remain on the V2.2 market pipeline."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
from contextlib import suppress, asynccontextmanager, ExitStack
from functools import partial
from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse
import uuid
from server.quote_credentials import config_dir, public_view, merged, save_quote, revision, session_revision, stop_intent, resolve_device_id, resolve_runtime_directory, recover_for_deployment, QuoteCredentialsBusy
from server.quote_deployment import deployment_guard, QuoteDeploymentBusy, safe_path
_REQUIRED=('QB_MYSQL_HOST','QB_MYSQL_USER','QB_MYSQL_PASSWORD','QB_MYSQL_DB')
class QuoteConfigurationError(ValueError):
    def __init__(self,code,note='行情配置保存或初始化失败，请检查配置后重试'):
        self.code=code
        super().__init__(note)
def _runtime_unavailable():
    return {'ok':False,'code':'QUOTE_RUNTIME_UNAVAILABLE',
            'note':'行情运行模块缺失或依赖未安装；请修复交付包中的 collector 及其依赖后重启服务'}
def database_options():
    if not all(os.environ.get(k,'').strip() for k in _REQUIRED):
        raise ValueError('尚未配置行情数据库；请配置 QB_MYSQL_HOST、USER、PASSWORD、DB')
    return dict(host=os.environ['QB_MYSQL_HOST'],port=int(os.environ.get('QB_MYSQL_PORT','3306')),
                user=os.environ['QB_MYSQL_USER'],password=os.environ['QB_MYSQL_PASSWORD'],
                database=os.environ['QB_MYSQL_DB'],charset='utf8mb4',autocommit=True,
                connect_timeout=5,read_timeout=8,write_timeout=8)
def check_database(options=None):
    """Read-only dependency check: never creates tables, migrates or truncates data."""
    try:
        options=database_options() if options is None else options
    except (ValueError,KeyError):
        return {'ok':False,'code':'QUOTE_DATABASE_NOT_CONFIGURED','note':'行情数据库参数尚未完整配置'}
    try:
        import pymysql
        from collector.store import Q_COLS,T_COLS
        with pymysql.connect(**options) as db:
            with db.cursor() as c:
                required={'qb_live_best_quote':set(Q_COLS)|{'id'},'qb_live_trade':set(T_COLS)|{'id'},
                          'qb_bond_dict':{'bond_uni_code','bond_code','bond_short_name'},'qb_broker':{'broker_id','broker_name'}}
                if os.environ.get('QB_DICTIONARY_SOURCE')=='innodealing':required['qb_bond_dict'].add('com_short_name')
                for table,columns in required.items():
                    c.execute('SHOW COLUMNS FROM '+table)
                    missing=columns-{r[0] for r in c.fetchall()}
                    if missing:
                        return {'ok':False,'code':'QUOTE_SCHEMA_MIGRATION_REQUIRED','note':'行情表缺列：'+table+'.'+','.join(sorted(missing))+'；须执行对应显式迁移，不能直接跳过'}
                c.execute('SELECT 1 FROM qb_bond_dict LIMIT 1')
                if c.fetchone() is None:
                    return {'ok':False,'code':'QUOTE_DICTIONARY_EMPTY','structure_ready':True,'note':'债券代码／简称字典为空；须先导入真实字典，不能用虚构代码填充'}
        return {'ok':True,'code':'QUOTE_DATABASE_READY','note':'行情数据库、报价表和真实债券字典可用'}
    except ImportError:
        return _runtime_unavailable()
    except Exception as exc:
        code=getattr(exc,'args',(None,))[0] if getattr(exc,'args',()) else None
        if code==1146:
            return {'ok':False,'code':'QUOTE_TABLE_MISSING','note':'行情数据库缺少必要表，请先应用行情建表脚本'}
        if code in (1044,1045):
            return {'ok':False,'code':'QUOTE_DATABASE_AUTH_FAILED','note':'行情数据库鉴权或访问权限不足'}
        return {'ok':False,'code':'QUOTE_DATABASE_UNAVAILABLE','note':'行情数据库连接失败，请核对数据库服务、地址和网络'}
class _Lease:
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
class QuoteControl:
    def __init__(self,*,directory=None,runtime_directory=None,reader=None,probe=None,session=None,db_check=None,login=None):
        self.directory=safe_path(directory) if directory else config_dir()
        self.runtime_directory=resolve_runtime_directory(self.directory,runtime_directory)
        self._resume_task=None
        self.reader=reader
        self._probe=probe;self._session=session;self._login=login
        self._db_check=db_check or (lambda:check_database(getattr(getattr(self.reader,"source",None),"connection_options",None)))
        self._lock=asyncio.Lock();self._task=None;self._lease=None
        self._state='stopped';self._note='采集尚未启动';self._code='QUOTE_STOPPED'
        self._stats={'quotes_received':0,'quotes_written':0,'trades_written':0,'decode_errors':0,'last_quote_at':None,'last_frame_at':None}
        self._reader_health={'ok':False,'note':'行情读取尚未开始','last_poll_at':None}
        self._last_probe=None;self._database=None
        self._dictionary_resolver=None
        self._pending_login=None;self._last_login_at=None
        self._public={'account':'','revision':None,**{key+'_set':False for key in ('password','cookie','sid','device_id')}}
        self._stats.update(dictionary_pending=0,dictionary_resolved=0,dictionary_failures=0)
        self._stats.update(snapshot_quotes='pending',snapshot_trades='pending')
    def _database_options(self):
        options=getattr(getattr(self.reader,"source",None),"connection_options",None)
        return options if options is not None else database_options()
    def status(self,user):
        data=public_view(self.directory,self.runtime_directory)
        self._public=data
        return self._status(data)
    def _status(self,data):
        active=self._task is not None and not self._task.done()
        return {**data,'configured':bool(data['password_set'] or ((data['cookie_set'] or data['sid_set']) and data['device_id_set'])),
                'managed':True,'source':'innodealing',
                'reader_configured':self.reader is not None,'collector_state':self._state,'collector_active':active,
                'note':self._note,'code':self._code,'stats':dict(self._stats),
                'database':self._database,'reader':dict(self._reader_health),'last_test':self._last_probe}
    def reader_result(self,*,ok,note):
        self._reader_health={'ok':ok,'note':note,'last_poll_at':time.time()}
    def _signin(self):
        if self._login is not None:return self._login
        from collector.qb_login import signin
        return signin
    @asynccontextmanager
    async def _operation(self,*,idle=False):
        stack=ExitStack()
        def acquire():
            stack.enter_context(deployment_guard(self.directory))
            lease=_Lease(self.runtime_directory/'operation.lock');lease.acquire()
            stack.callback(lease.release)
            if idle:
                collector=_Lease(self.runtime_directory/'collector.lock');collector.acquire()
                stack.callback(collector.release)
        try:
            await self._io(acquire)
            yield
        finally:
            # _io waits for even repeatedly cancelled acquisition to finish.
            stack.close()
    def _revision_check(self,body):
        if not isinstance(body,dict) or body.get('expected_revision')!=revision(self.directory,self.runtime_directory):
            raise ValueError('QUOTE_CONFIG_CHANGED_RELOAD：行情配置已变化或缺少版本，请刷新后重试')
        return {k:v for k,v in body.items() if k!='expected_revision'}
    async def _io(self,call,*args):
        task=asyncio.create_task(asyncio.to_thread(call,*args))
        try:return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A login/save owns the operation lease until its actual IO ends.
            while not task.done():
                try:await asyncio.shield(task)
                except asyncio.CancelledError:continue
                except Exception:break
            with suppress(Exception,asyncio.CancelledError):task.result()
            raise
    def _login_values(self,values):
        from collector.qb_login import QuoteLoginError
        account,password=values.get('account','').strip(),values.get('password','').strip()
        if not account or not password:raise ValueError('请先保存有效的用户名和密码')
        self._last_login_at=time.monotonic()
        session=self._signin()(account,password)
        if not isinstance(session,dict) or not isinstance(session.get('cookie'),str) or not session['cookie']:
            raise QuoteLoginError('登录未获得有效会话')
        device=resolve_device_id(session['cookie'],values.get('device_id',''),explicit=False) or uuid.uuid4().hex
        return {'account':account,'password':password,'cookie':session['cookie'],
                'sid':session.get('sid') or '','device_id':device}
    def _refresh_login(self,values,before_login=None):
        if self._pending_login is None:
            expected=session_revision(values,self.directory,self.runtime_directory)
            if before_login is not None:before_login()
            fresh=self._login_values(values)
            self._pending_login=(expected,dict(values),fresh)
        expected,previous,fresh=self._pending_login
        try:
            save_quote(fresh,self.directory,expected_revision=expected,runtime_directory=self.runtime_directory,session_values=previous)
        except (QuoteCredentialsBusy,QuoteDeploymentBusy):raise
        except ValueError as exc:
            self._pending_login=None
            if str(exc).startswith('QUOTE_CONFIG_CHANGED'):raise
            raise QuoteConfigurationError('QUOTE_CONFIG_SAVE_FAILED') from exc
        except OSError as exc:raise QuoteConfigurationError('QUOTE_CONFIG_SAVE_FAILED') from exc
        self._pending_login=None
        return fresh
    async def _request_login(self,values,*,persist=False):
        import httpx
        from collector.qb_login import QuoteLoginError
        try:return await self._io(self._refresh_login if persist else self._login_values,values)
        except QuoteLoginError as exc:
            raise QuoteConfigurationError('QUOTE_AUTH_REJECTED','行情登录被拒绝，请检查账号权限和密码') from exc
        except (httpx.TransportError,TimeoutError,ConnectionError) as exc:
            raise QuoteConfigurationError('QUOTE_LOGIN_NETWORK_FAILED','连不上行情登录服务，请检查网络后重试') from exc
        except httpx.HTTPStatusError as exc:
            network=exc.response.status_code>=500 or exc.response.status_code==429
            raise QuoteConfigurationError('QUOTE_LOGIN_NETWORK_FAILED' if network else 'QUOTE_AUTH_REJECTED',
                                          '行情登录服务暂不可用，请稍后重试' if network else '行情登录被拒绝，请检查账号权限和密码') from exc
    async def save(self,user,body):
        async with self._lock:
            async with self._operation(idle=True):
                payload=await self._io(self._revision_check,body)
                values=await self._io(merged,payload,self.directory,self.runtime_directory)
                supplied=isinstance(payload.get('password'),str) and bool(payload['password'].strip())
                if supplied:values=await self._request_login(values)
                try:await self._io(partial(save_quote,values if supplied else payload,self.directory,expected_revision=body['expected_revision'],runtime_directory=self.runtime_directory))
                except OSError as exc:raise QuoteConfigurationError('QUOTE_CONFIG_SAVE_FAILED') from exc
                self._last_probe=None
                return await self._io(self.status,user)
    async def test(self,user,body):
        async with self._lock:
            active=self._task is not None and not self._task.done()
            async with self._operation(idle=not active):
                payload=await self._io(self._revision_check,body)
                values=await self._io(merged,payload,self.directory,self.runtime_directory)
                self._last_probe=None
                if active:
                    if any(isinstance(v,str) and v.strip() for k,v in payload.items() if k!='account'):
                        raise ValueError('采集正在运行，请先停止再测试新的凭据')
                    return {'ok':self._state in ('subscribed','streaming'),'wss_open':self._state in ('subscribing','subscribed','streaming'),
                            'code':self._code,'note':'已复用当前采集状态，未再建立第二条行情连接','database':self._database,'saved':False}
                if (isinstance(payload.get('password'),str) and payload['password'].strip()) or (
                    (not (values['cookie'] or values['sid']) or not values['device_id']) and values['password'] and values['account']):
                    values=await self._request_login(values)
                try:
                    await self._dependencies(values)
                except ValueError as exc:
                    return {'ok':False,'wss_open':False,'saved':False,'code':getattr(exc,'code','QUOTE_DEPENDENCY_UNAVAILABLE'),
                            'note':str(exc),'database':self._database,'reader_configured':self.reader is not None}
                if self._probe:
                    result=await self._probe(values)
                else:
                    try:
                        from server.quote_probe import probe_quote,market_connect
                        from collector.qb_gateway import authenticate,WS
                        from collector.qb_ws import ws_url
                    except ImportError:
                        return {**_runtime_unavailable(),'wss_open':False,'saved':False}
                    result=await probe_quote(creds=lambda:(values['cookie'],values['device_id'],values['sid']),authenticate=authenticate,connect=market_connect,ws_url=ws_url,ws_base=WS)
                await self._io(self._revision_check,body)
                self._last_probe={**result,'at':time.time()}
                return {**result,'database':self._database,'reader_configured':self.reader is not None,'saved':False}
    async def _dependencies(self,values):
        if self.reader is None:raise QuoteConfigurationError('QUOTE_READER_NOT_CONFIGURED','行情读取未配置：须启用 XUNJIA_QUOTE_SOURCE=qb、行情数据库和 XUNJIA_QUOTE_CACHE')
        self._dictionary_resolver=None
        if os.environ.get('QB_DICTIONARY_SOURCE') or os.environ.get('QB_DICTIONARY_CONFIG'):
            try:
                from collector.bond_dictionary import resolver_from_env
                from collector.qb_gateway import merge_sid
                self._dictionary_resolver=await self._io(resolver_from_env,merge_sid(values['cookie'],values['sid']),values['device_id'])
            except Exception as exc:raise QuoteConfigurationError('QUOTE_DICTIONARY_INIT_FAILED','行情字典配置初始化失败，请检查字典配置') from exc
        self._database=await self._io(self._db_check)
        auto_dictionary=(os.environ.get('QB_DICTIONARY_SOURCE')=='innodealing'
                         and self._dictionary_resolver is not None
                         and self._database.get('code')=='QUOTE_DICTIONARY_EMPTY'
                         and self._database.get('structure_ready') is True)
        if not self._database['ok'] and not auto_dictionary:
            raise QuoteConfigurationError(self._database.get('code','QUOTE_DATABASE_UNAVAILABLE'),self._database.get('note','行情数据库不可用'))
        if auto_dictionary:self._database={**self._database,'dictionary_pending':True,'note':'行情表结构齐全；真实报价先入库，债券代码与简称将按真实uni异步补齐'}
    def _desired(self,value):
        with deployment_guard(self.directory):
            self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
            self.runtime_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
            fd,p=tempfile.mkstemp(prefix='.collector-',dir=self.runtime_directory)
            try:
                with os.fdopen(fd,'w') as f:json.dump({'enabled':value},f);f.flush();os.fsync(f.fileno())
                os.chmod(p,0o600);os.replace(p,self.directory/'collector-state.json')
                parent=os.open(self.directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                try:os.fsync(parent)
                finally:os.close(parent)
            finally:
                if os.path.exists(p):os.unlink(p)
    async def start(self,user,body=None,*,persist=True):
        async with self._lock:
            async with self._operation():
                if persist:await self._io(self._revision_check,body)
                if self._task and not self._task.done():return await self._io(self.status,user)
                lease=_Lease(self.runtime_directory/'collector.lock')
                try:
                    await self._io(lease.acquire)
                    values=await self._io(merged,{},self.directory,self.runtime_directory)
                    if (not (values['cookie'] or values['sid']) or not values['device_id']) and values['password'] and values['account']:
                        values=await self._request_login(values,persist=True)
                    if not (values['cookie'] or values['sid']) or not values['device_id']:raise ValueError('请先保存有效的用户名和密码')
                    await self._dependencies(values)
                    if persist:
                        await self._io(self._desired,True)
                        await self._io(partial(stop_intent,self.runtime_directory,pending=False))
                    self._lease=lease;self._state='starting';self._code='QUOTE_STARTING';self._note='正在认证并建立行情连接'
                    result=await self._io(self.status,user)
                    self._task=asyncio.create_task(self._supervise(values),name='innodealing-collector')
                except BaseException:lease.release();raise
                return {**result,'collector_active':True}
    async def _cancel_join(self,task,*,cancel=True):
        if cancel:task.cancel()
        parent=asyncio.current_task();before=parent.cancelling()
        while not task.done():
            try:await asyncio.shield(task)
            except asyncio.CancelledError:continue
            except Exception:break
        if cancel:
            with suppress(asyncio.CancelledError):task.result()
        else:task.result()
        return parent.cancelling()>before
    async def stop(self,user,*,persist=True):
        cancelled=False
        if persist and self._resume_task:
            cancelled=await self._cancel_join(self._resume_task)
            self._resume_task=None
        async with self._lock:
            if self._task:
                cancelled=(await self._cancel_join(self._task)) or cancelled
                self._task=None
            if self._lease:self._lease.release();self._lease=None
            self._pending_login=None
            self._state='stopped';self._code='QUOTE_STOPPED';self._note='采集已停止；历史行情保留，未删除数据'
            if persist:
                try:
                    await self._io(partial(stop_intent,self.runtime_directory,pending=True))
                except asyncio.CancelledError:cancelled=True
                except (OSError,ValueError):
                    self._code='QUOTE_STOP_INTENT_SAVE_FAILED';self._note='当前采集已停止，但停止意图保存失败；服务重启可能再次启动，请修复运行目录后重试'
                try:
                    await self._io(self._desired,False)
                    await self._io(partial(stop_intent,self.runtime_directory,pending=False))
                    self._code='QUOTE_STOPPED';self._note='采集已停止；历史行情保留，未删除数据'
                except asyncio.CancelledError:cancelled=True
                except (OSError,ValueError):
                    if self._code!='QUOTE_STOP_INTENT_SAVE_FAILED':
                        self._code='QUOTE_STOP_PENDING';self._note='当前采集已停止，停止状态待保存；已记录停止意图，重启后不会自动采集'
                        self._resume_task=asyncio.create_task(self._resume(),name='innodealing-stop-save')
            if cancelled:raise asyncio.CancelledError()
            if not persist:return
            try:return await self._io(self.status,user)
            except (QuoteCredentialsBusy,OSError,ValueError):return self._status(self._public)
    async def startup(self):
        if self._task is not None and not self._task.done():return
        if self._resume_task is None or self._resume_task.done():
            self._resume_task=asyncio.create_task(self._resume(),name='innodealing-resume')
    async def _resume(self):
        while True:
            try:
                # Runtime recovery owns the shared deployment gate and both
                # directory leases. Deployment callers instead own their EX gate.
                async with self._lock:
                    if await self._io(stop_intent,self.runtime_directory):
                        self._state='stopped';self._code='QUOTE_STOP_PENDING';self._note='当前采集已停止，停止状态待保存'
                        await self._io(self._desired,False)
                        await self._io(partial(stop_intent,self.runtime_directory,pending=False))
                        self._code='QUOTE_STOPPED';self._note='采集已停止；停止状态已保存'
                        return
                    async with self._operation(idle=True):
                        await self._io(recover_for_deployment,self.directory,self.runtime_directory)
                    saved=await self._io(lambda:json.loads((self.directory/'collector-state.json').read_text()))
                if saved.get('enabled') is not True:return
                await self.start('system',persist=False)
                return
            except FileNotFoundError:return
            except (QuoteDeploymentBusy,QuoteCredentialsBusy) as exc:
                if self._code!='QUOTE_STOP_PENDING':
                    self._state='waiting_upgrade' if isinstance(exc,QuoteDeploymentBusy) else 'retrying'
                    self._code=exc.code;self._note=str(exc)
                await asyncio.sleep(1)
            except asyncio.CancelledError:raise
            except Exception:
                if self._code=='QUOTE_STOP_PENDING':
                    self._note='当前采集已停止，停止意图已记录；配置补写失败，请修复后重试'
                    return
                self._state='error';self._code='QUOTE_RESUME_FAILED';self._note='行情恢复未完成，请在采集通道检查凭据和数据库后重新启动'
                return
    async def shutdown(self):
        cancelled=False
        if self._resume_task:
            cancelled=await self._cancel_join(self._resume_task)
            self._resume_task=None
        stopping=asyncio.create_task(self.stop('system',persist=False))
        cancelled=(await self._cancel_join(stopping,cancel=False)) or cancelled
        if cancelled:raise asyncio.CancelledError()
    def _update(self,**values):
        for key in self._stats:
            if key in values:self._stats[key]=values[key]
        if 'state' in values:self._state=values['state']
        stages={
            'subscribing':('QUOTE_SUBSCRIPTION_PENDING','行情连接已建立并发送订阅，等待订阅确认或有效行情'),
            'subscribed':('QUOTE_SUBSCRIBED','行情订阅已确认，尚未收到本连接的实时行情'),
            'streaming':('QUOTE_DATA_RECEIVED','已收到有效实时行情；实际入库数量请查看计数'),
        }
        if self._state in stages:self._code,self._note=stages[self._state]
        if 'unavailable' in (self._stats.get('snapshot_quotes'),self._stats.get('snapshot_trades')):
            self._note+='；当日快照补取未完成，当前只显示已成功采集的数据'
    async def _supervise(self,values):
        attempt=0;logins=0;refresh=False
        healthy_since=None;last_data_at=None;last_quotes=0
        session_started=None;first_session_data_at=None
        def update(**data):
            nonlocal attempt,logins,healthy_since,last_data_at,last_quotes,first_session_data_at
            # ACKs and one frame cannot prove a recovered feed. Require five
            # minutes of advancing quotes with no gap exceeding one minute.
            count=data.get('quotes_received',0)
            if data.get('state')=='streaming' and count>last_quotes:
                now=time.monotonic()
                if first_session_data_at is None:first_session_data_at=now
                if healthy_since is None or last_data_at is None or now-last_data_at>60:healthy_since=now
                last_data_at=now;last_quotes=count
                if now-healthy_since>=300:attempt=0;logins=0
            self._update(**data)
        def login_started():
            nonlocal logins
            logins+=1
        try:
            while True:
                try:
                    if refresh:
                        self._state='connecting';self._code='QUOTE_LOGIN_REFRESH';self._note='行情认证失效，等待恢复条件后重新登录'
                        if self._pending_login is None and logins>=3:
                            self._state='auth_failed';self._code='QUOTE_AUTH_REJECTED';self._note='行情认证无法恢复，请检查账号及认证服务后重试'
                            return
                        if self._pending_login is None and self._last_login_at is not None:
                            delay=self._last_login_at+60*(2**max(logins-1,0))-time.monotonic()
                            if delay>0:await asyncio.sleep(delay)
                        async with self._operation():
                            fresh=await self._io(merged,{},self.directory,self.runtime_directory)
                            if not fresh.get('password') or not fresh.get('account'):
                                self._state='auth_failed';self._code='QUOTE_AUTH_REJECTED';self._note='行情认证无法恢复，请检查账号及认证服务后重试'
                                return
                            self._state='connecting';self._code='QUOTE_LOGIN_REFRESH';self._note='行情认证失效，正在重新登录'
                            values=await self._io(self._refresh_login,fresh,login_started)
                            if os.environ.get('QB_DICTIONARY_SOURCE') or os.environ.get('QB_DICTIONARY_CONFIG'):
                                try:
                                    from collector.bond_dictionary import resolver_from_env
                                    from collector.qb_gateway import merge_sid
                                    self._dictionary_resolver=await self._io(resolver_from_env,merge_sid(values['cookie'],values['sid']),values['device_id'])
                                except Exception as exc:raise QuoteConfigurationError('QUOTE_DICTIONARY_INIT_FAILED','行情字典初始化失败，请检查字典配置') from exc
                            refresh=False
                    self._state='connecting'
                    # Quote counters belong to one socket; the stable time
                    # window survives a proven normal token rotation.
                    last_quotes=0;first_session_data_at=None;session_started=time.monotonic()
                    if self._session:await self._session(values,update)
                    else:
                        from collector.managed_session import collect
                        await collect(values,update,self._database_options(),dictionary_resolver=self._dictionary_resolver)
                    raise ConnectionError('PUBLIC_FEED_ENDED')
                except asyncio.CancelledError:raise
                except ImportError:
                    result=_runtime_unavailable()
                    self._state='error';self._code=result['code'];self._note=result['note'];return
                except (QuoteDeploymentBusy,QuoteCredentialsBusy) as exc:
                    healthy_since=None;last_data_at=None
                    self._state='waiting_upgrade' if isinstance(exc,QuoteDeploymentBusy) else 'retrying'
                    self._code=exc.code;self._note=str(exc)
                    await asyncio.sleep(1)
                except QuoteConfigurationError as exc:
                    self._state='error';self._code=exc.code;self._note=str(exc);return
                except Exception as exc:
                    import httpx
                    from collector.qb_login import QuoteLoginError
                    from collector.qb_gateway import QuoteAuthenticationError
                    token_expired=isinstance(exc,QuoteAuthenticationError) and str(exc)=='QUOTE_TOKEN_EXPIRED'
                    now=time.monotonic()
                    if (token_expired and first_session_data_at is not None and last_data_at is not None
                            and last_data_at>first_session_data_at and now-last_data_at<=60):
                        self._state='connecting';self._code='QUOTE_TOKEN_REFRESH';self._note='行情令牌正常到期，正在沿用现有会话续期'
                        # Even an unusually short but data-bearing token cannot
                        # create an unpaced authentication loop.
                        delay=5-(now-session_started)
                        if delay>0:await asyncio.sleep(delay)
                        continue
                    healthy_since=None;last_data_at=None
                    denied=(isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code in (401,403)) or (
                        isinstance(exc,QuoteAuthenticationError) and str(exc)=='QUOTE_AUTH_REJECTED')
                    if denied or isinstance(exc,QuoteLoginError):
                        refresh=True
                        if isinstance(exc,QuoteLoginError):
                            self._state='auth_failed';self._code='QUOTE_AUTH_REJECTED';self._note='行情登录被拒绝，请检查账号及认证服务后重试';return
                        continue
                    if isinstance(exc,ValueError) and str(exc).startswith('QUOTE_CONFIG_CHANGED'):
                        self._pending_login=None
                        values=await self._io(merged,{},self.directory,self.runtime_directory)
                        refresh=False
                        continue
                    network=isinstance(exc,(httpx.TransportError,TimeoutError,ConnectionError)) or (isinstance(exc,httpx.HTTPStatusError) and (exc.response.status_code>=500 or exc.response.status_code==429))
                    connection_code=getattr(exc,'code','QUOTE_CONNECTION_FAILED')
                    if isinstance(exc,QuoteAuthenticationError):
                        connection_code=('QUOTE_TOKEN_EXPIRED' if token_expired else
                            'QUOTE_TOKEN_MISSING' if str(exc) in ('QUOTE_TOKEN_MISSING','authenticate 未返回 token')
                            else 'QUOTE_AUTH_PROTOCOL_ERROR')
                    self._code='QUOTE_LOGIN_NETWORK_FAILED' if refresh and network else ('QUOTE_LOGIN_FAILED' if refresh else connection_code)
                    if refresh and not network:
                        self._state='error';self._note='行情重新登录未完成，请检查登录服务及配置';return
                    self._note='行情登录网络暂不可用，正在有界重试' if refresh else '行情连接或入库中断，正在有界退避重连；错误详情不含凭据'
                    self._state='retrying'
                    attempt+=1
                    if (refresh and logins>=3) or attempt>=4:
                        self._state='error';self._note='行情恢复重试额度已用尽，请检查网络及服务后重新启动';return
                    await asyncio.sleep((5,10,30)[min(attempt-1,2)])
        finally:
            if self._lease:self._lease.release();self._lease=None
class UnavailableQuoteControl:
    """Expose a known unsafe configuration without touching its rejected path."""
    def __init__(self,code):
        self.code=code;self.reader=None
        self.directory=Path(os.environ.get('QB_CONFIG_DIR') or Path.home()/'.config/qb').expanduser()
    def status(self,user):
        return {'account':'','revision':None,'configured':False,'managed':True,'source':'innodealing',
                'reader_configured':False,'collector_state':'error','collector_active':False,
                'code':self.code,'note':'行情配置路径不安全，行情已禁用；请修复配置路径后重启服务',
                'stats':{},'database':None,'reader':{'ok':False},'last_test':None,
                **{key+'_set':False for key in ('password','cookie','sid','device_id')}}
    def reader_result(self,**kwargs):pass
    async def startup(self):pass
    async def shutdown(self):pass
    async def save(self,*args,**kwargs):raise QuoteConfigurationError(self.code)
    async def test(self,*args,**kwargs):raise QuoteConfigurationError(self.code)
    async def start(self,*args,**kwargs):raise QuoteConfigurationError(self.code)
    async def stop(self,user,**kwargs):return self.status(user)

def quote_router(control):
    r=APIRouter(prefix='/api/im/quote')
    async def invoke(call):
        try:return {'ok':True,'data':await call}
        except (QuoteConfigurationError,QuoteDeploymentBusy,QuoteCredentialsBusy) as exc:
            return JSONResponse({'ok':False,'code':exc.code,'hint':str(exc)},status_code=400)
    @r.get('')
    def status(request:Request):
        try:return {'ok':True,'data':control.status(request.state.user.user_id)}
        except QuoteCredentialsBusy as exc:
            return JSONResponse({'ok':False,'code':exc.code,'hint':str(exc)},status_code=409)
    @r.put('')
    async def save(request:Request,body:dict=Body(default_factory=dict)):
        return await invoke(control.save(request.state.user.user_id,body))
    @r.post('/test')
    async def test(request:Request,body:dict=Body(default_factory=dict)):
        return await invoke(control.test(request.state.user.user_id,body))
    @r.post('/start')
    async def start(request:Request,body:dict=Body(default_factory=dict)):
        return await invoke(control.start(request.state.user.user_id,body))
    @r.post('/stop')
    async def stop(request:Request):return await invoke(control.stop(request.state.user.user_id))
    return r
