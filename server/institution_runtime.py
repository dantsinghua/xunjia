"""One institutional directory consumer; one selected account per signed-in workspace."""
from __future__ import annotations
from contextvars import ContextVar
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
import uuid
from urllib.parse import urlsplit
from relay.file_gateway import GatewayAuth,FileGatewayError
from relay.file_gateway_connection import connection_client,protected_auth_path,TLS_FIELDS,resolve_tls_files
from relay.gateway_paths import CONTRACT,DIRECTORY_PATH,ORGANIZATION_PATH,OFFLINE_SECONDS,InstitutionKeys,account_paths
from .retained_archive import InstitutionArchive
from .retained_directory import InstitutionDirectory
from relay.protocol import token
from .institution_transport import InstitutionTransport
from .institution_claim_channel import ClaimChannel, managed
from . import account_claims
from .receiver_ledger import account_lock
from .institution_settings import atomic_write
from . import manual_fence_sync
from .egress_policy import check_host

logger=logging.getLogger(__name__)
_RETIRING_ADAPTER=ContextVar("retiring_institution_adapter",default=None)
_AUTH_FILE=re.compile(r'institution-auth-[0-9a-f]{32}\.yaml')


class _RedactedFailure(Exception):
    """Carries the original traceback without exception text that may hold endpoints or keys."""


class InstitutionRuntime:
    def __init__(self, repository, transport, config_path, state_path, *, clock=time.time, client_factory=None):
        self.repository,self.transport=repository,transport;self.path=Path(config_path)
        self.root=Path(state_path)/"institution-path-v1";self.clock=clock
        self.claims=ClaimChannel(self)
        self._lock=threading.RLock();self._tick_lock=threading.Lock()
        self._stop=threading.Event();self._thread=None;self._lease=None
        self.background_enabled=True;self.changing=False
        self._factory=client_factory;self.config=None;self.auth=None;self.keys=None;self.directory=None;self.archive=None
        self.errors={};self._auth_path=None;self._auth_stamp=None;self._tls_material=();self._tls_retry_after=0;self._last_friends={};self._last_org_request=0;self.applied_revision="";self._last_archive_prune=0
        self.download_retention={"retention_days":30,"state":"not_run"}
        self._retention_after=""
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        from .institution_transition import ConfigTransition
        transition=ConfigTransition(self.path,self.repository,lock_dir=self.root/'config-locks')
        with transition.locked():
            transition.recover()
            if self.path.is_file():self.load()

    @property
    def configured(self):return self.config is not None

    def _failed(self, key, exc, code=None):
        code=code or getattr(exc,"code",None) or type(exc).__name__
        if self.errors.get(key)!=code:
            logger.error("机构文件通道 %s 失败：%s",key,code,
                exc_info=(_RedactedFailure,_RedactedFailure(type(exc).__name__),exc.__traceback__))
        self.errors[key]=code

    def _recovered(self, key):
        if self.errors.pop(key,None) is not None:logger.info("机构文件通道 %s 已恢复",key)

    @staticmethod
    def _file_stamp(info):
        return info.st_dev,info.st_ino,info.st_mode,info.st_size,info.st_mtime_ns,info.st_ctime_ns

    def _auth_current(self):
        try:return self._auth_path is not None and self._file_stamp(self._auth_path.stat())==self._auth_stamp
        except OSError:return False

    def _read_auth(self,path):
        with os.fdopen(os.open(path,os.O_RDONLY|os.O_NONBLOCK),'rb') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or not 0<info.st_size<=16384:
                raise ValueError('文件中转凭据权限或大小无效')
            stamp=self._file_stamp(info)
            data=stream.read(16385)
            if len(data)!=info.st_size or self._file_stamp(path.stat())!=stamp or self._file_stamp(os.fstat(stream.fileno()))!=stamp:
                raise ValueError('文件中转凭据正在变化，请重新读取')
        return GatewayAuth.from_yaml(data.decode('utf-8-sig')),stamp

    def _config_and_auth_current(self):
        from .institution_transition import ConfigTransition
        try:
            return (not os.path.lexists(ConfigTransition(self.path,self.repository,lock_dir=self.root/'config-locks').journal)
                    and self.path.is_file() and self._auth_current()
                    and hashlib.sha256(self.path.read_bytes()).hexdigest()==self.applied_revision)
        except OSError:return False

    def _configuration_current(self):
        return self._config_and_auth_current() and self._tls_current()

    def _tls_current(self):
        try:return self.configured and self._file_watermarks(self.config)==self._tls_material
        except (OSError,ValueError):return False

    def load(self):
        if self.path.stat().st_mode & 0o077 or self.path.stat().st_size>65536:raise ValueError("机构连接配置权限或大小无效")
        raw=self.path.read_bytes();config=resolve_tls_files(json.loads(raw),self.path.parent)
        if not isinstance(config,dict) or config.get("contract")!=CONTRACT:raise ValueError("机构文件通道合同不匹配")
        if set(config)-{"contract","base_url","auth_file","hostname","addresses","directory_state_dir",*TLS_FIELDS}:raise ValueError("机构配置含不允许字段；路径由系统内置")
        auth_path=protected_auth_path(self.path,config["auth_file"])
        auth,stamp=self._read_auth(auth_path)
        keys=InstitutionKeys.from_auth(auth)
        if self.keys is not None and keys.institution_id!=self.keys.institution_id:raise ValueError("机构凭据已变化，请保存配置清空旧业务后重新选择账号")
        _,material=self._checked_tls_client(config,auth)
        self._auth_path,self._auth_stamp=auth_path,stamp
        self._tls_material=material
        self.config,self.auth,self.keys=config,auth,keys
        self.state=self.root/keys.institution_id;self.state.mkdir(parents=True,exist_ok=True,mode=0o700)
        if 'directory_state_dir' in config and (not isinstance(config['directory_state_dir'],str) or not config['directory_state_dir'].strip()):
            raise ValueError('共享机构目录状态路径无效')
        directory_root=Path(config['directory_state_dir']).expanduser() if config.get('directory_state_dir') else self.root
        if not directory_root.is_absolute():directory_root=self.path.parent/directory_root
        self.directory=InstitutionDirectory(directory_root/keys.institution_id/"directory.db",keys,clock=self.clock)
        self.archive=InstitutionArchive(self.state/"archive",clock=self.clock)
        self.applied_revision=hashlib.sha256(raw).hexdigest()

    def client(self, path):
        if not self.configured:raise ValueError("请先配置机构文件中转服务")
        return self._factory(path) if self._factory else connection_client(self.config,self.auth,path=path)

    def availability(self, wb, uid, *, owner=None):
        """A missing heartbeat cannot establish that the native app logged out."""
        if self.changing or not self._configuration_current():
            return {"ready":False,"code":"INSTITUTION_CONFIG_STALE","hint":"文件中转配置已变化，请重新读取并应用配置"}
        row=(self.claims.account(owner,wb,uid) if owner else self.directory.account(wb,uid)) if self.directory else None
        if row is not None and row.get('channel')!='qidian':
            return {"ready":False,"code":"COLLECTOR_CHANNEL_UNSUPPORTED","hint":"询价工作台只允许选择企点账号"}
        if row is None:
            return {"ready":False,"code":"COLLECTOR_NOT_DISCOVERED","hint":"尚未收到当前企点号的采集目录"}
        if row.get("state")=="conflict":
            return {"ready":False,"code":"COLLECTOR_IDENTITY_CONFLICT","hint":"同一企点号被多个采集工作台同时上报，请核对当前采集端"}
        stamp=row.get("updated_at")
        if type(stamp) not in (int,float) or not 0<=self.clock()-stamp<OFFLINE_SECONDS:
            return {"ready":False,"code":"COLLECTOR_HEARTBEAT_STALE","hint":"采集通道心跳已过期，无法确认收发状态，请检查文件中转连接"}
        if not row["available"]:
            return {"ready":False,"code":"COLLECTOR_NOT_READY","hint":"采集端报告收发未就绪，请检查采集端通道状态"}
        return {"ready":True,"code":"READY","hint":"采集通道心跳正常"}

    def online(self, wb, uid, *, owner=None):
        return self.availability(wb,uid,owner=owner)["ready"]

    @staticmethod
    def _confirmed_context(preferences):
        # A handshake is durable proof, not a cached online check. Current
        # ownership/availability is checked separately by readiness_guard.
        return bool(preferences.get('context_ready')
                    and not preferences.get('relay_key_confirmation_pending')
                    and not preferences.get('claim_release')
                    and preferences.get('claim_switch',{}).get('state')!='pending')

    def adapter(self, owner, wb, uid, *, preferences=None):
        with self._lock:
            account=self.claims.account(owner,wb,uid)
            if account is not None and account.get('channel')!='qidian':raise ValueError('询价工作台只允许选择企点账号')
            preferences=self.repository.preferences(owner) if preferences is None else preferences
            context=preferences.get("context_id")
            key=(owner,uid,"oss");old=self.transport.adapters.get(key)
            claim=preferences.get(account_claims.KEY,{})
            is_managed=managed(account) or bool(claim)
            if (isinstance(old,InstitutionTransport) and old.binding.channel=='qidian' and old.binding.workbench_id==wb
                    and old.context_id==context and old.context_version==preferences.get("context_version",0)
                    and old.wire_epoch==preferences.get('relay_wire_epoch') and old.claim_record==claim
                    and old.managed_claim==is_managed and old.releasing==bool(preferences.get('claim_release'))
                    and old.switching==(preferences.get('claim_switch',{}).get('state')=='pending')
                    and old.transport_renewal_pending==bool(preferences.get('relay_key_confirmation_pending'))):
                old.context_ready=self._confirmed_context(preferences)
                return old
            binding=self.keys.binding(wb,uid,owner);paths=account_paths(wb,uid)
            ledger=[owner,wb,uid,context]
            if preferences.get('relay_wire_epoch'):
                ledger.append(preferences['relay_wire_epoch'])
            ident=hashlib.sha256(json.dumps(ledger).encode()).hexdigest()
            adapter=InstitutionTransport(binding,self.client(paths["uplink_path"]),self.client(paths["downlink_path"]),self.state/"accounts"/(ident+".db"),role="service",institution_owner=self.keys.owner_id,clock=self.clock)
            adapter.online_guard=lambda:self.online(wb,uid,owner=owner)
            adapter.context_id=context;adapter.context_version=preferences.get("context_version",0)
            adapter.wire_epoch=preferences.get('relay_wire_epoch')
            adapter.transport_renewal_pending=bool(preferences.get('relay_key_confirmation_pending'))
            adapter.managed_claim=is_managed
            adapter.claim_record=claim
            adapter.releasing=bool(preferences.get('claim_release'))
            adapter.switching=preferences.get('claim_switch',{}).get('state')=='pending'
            adapter.context_ready=self._confirmed_context(preferences)
            adapter.readiness_guard=lambda:self.claims.permits_adapter(adapter)
            adapter.publication_guard=lambda:(_RETIRING_ADAPTER.get() is adapter and not adapter.managed_claim
                or (not self.changing and self.current_adapter(owner) is adapter and adapter.readiness_guard()))
            adapter.fence_sync=preferences.get("manual_fence_sync")
            adapter.active_guard=lambda command:self.current_adapter(owner) is adapter and command.get("context_id")==adapter.context_id and adapter.context_ready
            adapter.manifest_handler=lambda data:self.accept_manifest(owner,adapter,data)
            adapter.catalog_provider=lambda:{"account_uid":uid,"workbench_id":wb,"capabilities":self.claims.account(owner,wb,uid).get("capabilities",[]) if self.online(wb,uid,owner=owner) else []}
            adapter.contacts_provider=lambda:self.claims.contacts(owner,wb,uid)
            return adapter

    def current_adapter(self, owner):
        if not self._configuration_current():return None
        binding=self.repository.binding_for(owner)
        if not binding:return None
        prefs=self.repository.preferences(owner)
        if prefs.get("relay_contract")!=CONTRACT or prefs.get("relay_institution_id")!=self.keys.institution_id:return None
        adapter=self.transport.adapters.get((owner,binding["account_uid"],"oss"))
        if not isinstance(adapter,InstitutionTransport) or getattr(adapter.binding,'channel','qidian')!='qidian' or adapter.binding.workbench_id!=binding["workbench_id"]:return None
        if adapter.context_id!=prefs.get("context_id"):return None
        if (prefs.get(account_claims.KEY) or getattr(adapter,'managed_claim',False)) and (
                getattr(adapter,'claim_record',{})!=prefs.get(account_claims.KEY,{})
                or adapter.context_version!=prefs.get('context_version')
                or adapter.wire_epoch!=prefs.get('relay_wire_epoch')):
            adapter=self.install(owner,binding["workbench_id"],binding["account_uid"])
        adapter.context_ready=self._confirmed_context(prefs)
        return adapter

    def recover_manual_fence(self,owner,context,command_id):
        token(command_id)
        with self._lock:
            adapter=self.current_adapter(owner)
            if not adapter or not context or adapter.context_id!=context or not adapter.context_ready:
                raise ValueError("MANUAL_FENCE_CONTEXT_CHANGED")
            with self.repository.write(owner) as tx:
                binding=self.repository.require_binding(tx,owner)
                prefs=json.loads(binding['config_json'])
                if (prefs.get('context_id')!=context or prefs.get('context_version')!=adapter.context_version
                        or not prefs.get('context_ready') or binding['account_uid']!=adapter.binding.account_uid
                        or binding['workbench_id']!=adapter.binding.workbench_id):
                    raise ValueError("MANUAL_FENCE_CONTEXT_CHANGED")
                before=prefs['context_version']
                state=manual_fence_sync.begin(self.repository,tx,owner,binding,prefs,command_id)
                if prefs['context_version']!=before:
                    if prefs.get(account_claims.KEY,{}).get('state')=='held':
                        prefs['claim_fence_version']={'request_id':prefs[account_claims.KEY]['request']['request_id'],
                                                      'version':prefs['context_version']}
                    tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs,ensure_ascii=False),owner))
            adapter.context_version=prefs['context_version']
            adapter.fence_sync=prefs.get('manual_fence_sync')
            if adapter.fence_sync:self.request_context(adapter)
            return {'state':state,'command_id':command_id}

    def request_context(self, adapter):
        sync=getattr(adapter,"fence_sync",None)
        if not adapter.context_id or (adapter.context_ready and not sync):return
        if getattr(adapter,'managed_claim',False) and not self.claims.permits_adapter(adapter):return
        if sync and self.clock()-sync["requested_at"]>60:return
        if self.clock()-getattr(adapter,"_context_last",0)<2:return
        adapter._context_last=self.clock()
        try:
            payload={"contract":CONTRACT,"op":"activate_context","context_id":adapter.context_id,
                     "context_version":adapter.context_version}
            if getattr(adapter,'managed_claim',False):
                payload['renewal_challenge']=adapter.claim_record['request']['renewal_challenge']
            elif getattr(adapter,'transport_renewal_pending',False):
                payload['renewal_challenge']=adapter.wire_epoch
            adapter.publish_manifest(payload)
            self._recovered("context:"+adapter.binding.account_uid)
        except Exception as exc:self._failed("context:"+adapter.binding.account_uid,exc)

    def retire_context(self, adapter, *, notify=True):
        adapter.context_ready=False
        retiring=_RETIRING_ADAPTER.set(adapter)
        try:
            if notify and not getattr(adapter,'managed_claim',False):
                adapter.publish_manifest({"contract":CONTRACT,"op":"activate_context","context_id":uuid.uuid4().hex,
                    "context_version":max(int(self.clock()*1000000),adapter.context_version+1)})
                self._recovered("retired_context")
        except Exception as exc:
            self._failed("retired_context",exc)
        finally:_RETIRING_ADAPTER.reset(retiring)
        # Retained journals are evidence, including ambiguous upload/download
        # outcomes. Detaching the adapter and context guard retire execution;
        # neither scope contents nor UNKNOWN may be erased as cleanup.

    def accept_manifest(self, owner, adapter, data):
        payload=data["payload"]
        if payload.get("op")!="context_ready":return self.archive.accept(data)
        if (payload.get("context_id")!=adapter.context_id or type(payload.get("context_version")) is not int
                or payload['context_version']!=adapter.context_version):return
        peers=payload.get("peers");epoch=payload.get("account_epoch",0)
        if not isinstance(peers,dict) or type(epoch) is not int or epoch<0:raise ValueError("CONTEXT_ACK_INVALID")
        with self.repository.write(owner) as tx:
            binding=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
            if not binding:return
            prefs=json.loads(binding['config_json'])
            if prefs.get('context_id')!=adapter.context_id or prefs.get('context_version')!=adapter.context_version:return
            if binding['workbench_id']!=adapter.binding.workbench_id or binding['account_uid']!=adapter.binding.account_uid:return
            if getattr(adapter,'managed_claim',False) or account_claims.KEY in prefs:
                row=self.claims.account(owner,binding['workbench_id'],binding['account_uid'])
                if (not self.claims.allowed(owner,binding['workbench_id'],binding['account_uid'],prefs,row)
                        or prefs.get('claim_release')
                        or payload.get('renewal_challenge')!=prefs[account_claims.KEY]['request']['renewal_challenge']):
                    return
                if prefs.get('context_ready') and not prefs.get('relay_key_confirmation_pending') and not prefs.get('manual_fence_sync'):
                    adapter.context_ready=self._confirmed_context(prefs)
                    return
                prefs.pop('relay_key_confirmation_pending',None)
            elif prefs.get('relay_key_confirmation_pending'):
                expected=prefs.get('relay_wire_epoch')
                if not expected or getattr(adapter,'wire_epoch',None)!=expected or payload.get('renewal_challenge')!=expected:
                    return
                prefs.pop('relay_key_confirmation_pending')
            elif prefs.get('context_ready') and not prefs.get('manual_fence_sync'):
                adapter.context_ready=self._confirmed_context(prefs)
                return  # Repair memory only; never replace an established fence.
            if prefs.get('manual_fence_sync'):
                if adapter.binding.owner_user_id!=owner or not manual_fence_sync.complete(self.repository,tx,owner,binding,prefs,payload):
                    self.errors['context:'+adapter.binding.account_uid]='MANUAL_FENCE_SYNC_PROOF_INVALID'
                    return
            elif not prefs.get('context_ready'):
                prefs.update(context_ready=True,context_epoch=epoch,context_peers=peers)
            tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs,ensure_ascii=False),owner))
        adapter.context_ready=True
        adapter.transport_renewal_pending=False
        adapter.fence_sync=None
        self.errors.pop("context:"+adapter.binding.account_uid,None)

    def install(self, owner, wb, uid):
        adapter=self.adapter(owner,wb,uid)
        return self.attach(owner,uid,adapter)

    def attach(self,owner,uid,adapter):
        for key,previous in self.transport.adapters.items():
            if key[0]==owner and key[2]=="oss" and previous is not adapter:
                previous.context_ready=False  # Detached objects cannot retain an execution grant.
        self.transport.adapters={k:v for k,v in self.transport.adapters.items() if k[0]!=owner or k[2]!="oss"} | {(owner,uid,"oss"):adapter}
        return adapter

    def _binding_keys_changed(self):
        if not self.configured:return False
        tags=self._credential_tags(self.config,self.keys)
        with self.repository.db.transaction(write=False) as tx:
            rows=tx.execute('SELECT config_json FROM xj2_binding').fetchall()
        for row in rows:
            prefs=json.loads(row['config_json'])
            if prefs.get('relay_contract')==CONTRACT and (prefs.get('relay_institution_id')!=self.keys.institution_id
                    or any(prefs.get(k)!=v for k,v in tags.items())):
                return True
        return False

    def restore(self):
        if not self.configured:return
        with self.repository.db.transaction(write=False) as tx:
            bindings=[dict(r) for r in tx.execute("SELECT owner_id,workbench_id,account_uid,config_json FROM xj2_binding").fetchall()]
        for row in bindings:
            prefs=json.loads(row["config_json"])
            if prefs.get("relay_contract")==CONTRACT:
                if prefs.get("relay_institution_id")!=self.keys.institution_id:raise ValueError("已选账号不属于当前机构连接，请保存配置清空旧业务后重新选择账号")
                tags=self._credential_tags(self.config,self.keys)
                if any(k not in prefs for k in tags):
                    with self.repository.db.transaction() as tx:
                        current=tx.execute('SELECT owner_id,workbench_id,account_uid,config_json FROM xj2_binding WHERE owner_id=?'
                                           + (' FOR UPDATE' if tx.mysql else ''),(row['owner_id'],)).fetchone()
                        if current is None or current['config_json']!=row['config_json']:continue
                        self._rotate_wire_epoch(tx,uuid.uuid4().hex,tags,bindings=[current])
                self.install(row["owner_id"],row["workbench_id"],row["account_uid"])

    def _reset_changed_native_accounts(self):
        """A signed fresh catalog proves a physical slot now uses another login.

        Expiry, missing heartbeats and an empty catalog are NOT account changes.
        Archive the old execution scope and require explicitly selecting the new UID.
        """
        from .fresh_state import clear_workspace
        books={row["workbench_id"]:row for row in self.directory.catalog()["workbenches"]}
        with self.repository.db.transaction(write=False) as tx:
            bindings=[dict(row) for row in tx.execute("SELECT * FROM xj2_binding").fetchall()]
        for binding in bindings:
            prefs=json.loads(binding['config_json']);slot=prefs.get('collector_account_id')
            book=books.get(binding['workbench_id'])
            if not slot or not book or book.get('stale'):continue
            rows=[row for row in book['accounts'] if row.get('channel')=='qidian' and row['account_id']==slot and row.get('available')]
            if len(rows)!=1 or rows[0]['account_uid']==binding['account_uid']:continue
            owner=binding['owner_id'];old_adapter=self.current_adapter(owner)
            with self.repository.write(owner) as tx:
                current=tx.execute("SELECT * FROM xj2_binding WHERE owner_id=?",(owner,)).fetchone()
                if not current or any(current[key]!=binding[key] for key in ('account_uid','workbench_id','version','config_json')):continue
                retained=clear_workspace(tx,owner,clock=self.repository.clock)
                tx.execute("DELETE FROM xj2_binding WHERE owner_id=?",(owner,))
                tx.execute("UPDATE xj2_owner SET projection_version=projection_version+1 WHERE owner_id=?",(owner,))
                self.repository.audit(tx,owner,'native_account_changed',rows[0]['account_uid'],
                    {'workbench_id':binding['workbench_id'],'previous_account_uid':binding['account_uid'],
                     'collector_account_id':slot,'retained_counts':retained})
            self.transport.adapters={key:value for key,value in self.transport.adapters.items() if key[0]!=owner}
            if old_adapter is not None:self.retire_context(old_adapter,notify=False)

    def _refresh_external_tls(self):
        """Rebuild clients in this worker; never stop/join the tick thread itself."""
        from .institution_transition import ConfigTransition
        transition=ConfigTransition(self.path,self.repository,lock_dir=self.root/'config-locks')
        try:
            with transition.locked(blocking=False),self._tick_lock:
                with self._lock:
                    if self.changing or not self._config_and_auth_current() or self._tls_current():return
                    self.changing=True
                try:
                    client,material=self._checked_tls_client(self.config,self.auth)
                    client.pending()
                    with self._lock:
                        if not self._config_and_auth_current() or material!=self._file_watermarks(self.config):
                            raise ValueError('证书或配置已变化，请重新验证')
                        self.transport.adapters={}
                        prior=self._tls_material
                        self._tls_material=material
                        try:self.restore()
                        except BaseException:
                            self._tls_material=prior
                            raise
                        self._recovered('configuration')
                        self._tls_retry_after=0
                except Exception as exc:
                    self._tls_retry_after=time.monotonic()+10
                    self._failed('configuration',exc,'INSTITUTION_TLS_RENEWAL_PENDING')
                finally:
                    with self._lock:self.changing=False
        except BlockingIOError:
            pass  # A normal settings save already owns this configuration.

    def tick(self):
        # The runtime lock only guards in-memory adapters and configuration
        # switching; gateway and retention I/O run on a snapshot outside it.
        if self.configured and not self.changing and self._config_and_auth_current() and not self._tls_current():
            if time.monotonic()>=self._tls_retry_after:self._refresh_external_tls()
            return
        with self._tick_lock:
            with self._lock:
                if not self.configured:return
                if not self._configuration_current():
                    self.errors['configuration']='INSTITUTION_CONFIG_STALE'
                    return
                directory,keys=self.directory,self.keys
                client=self._client_snapshot()
            self._prune_retention(directory)
            self._consume_directory(directory,keys,client)
            with self._lock:
                if directory is not self.directory:return
                self._reset_changed_native_accounts()
                adapters=[adapter for adapter in self.transport.adapters.values()
                          if isinstance(adapter,InstitutionTransport) and getattr(adapter.binding,'channel','qidian')=='qidian']
            for adapter in adapters:
                b=adapter.binding
                if adapter.managed_claim or adapter.switching or managed(self.claims.account(b.owner_user_id,b.workbench_id,b.account_uid)):
                    try:
                        self.claims.sync_directory(b.owner_user_id)
                        self.claims.progress(b.owner_user_id,b.workbench_id,b.account_uid)
                        adapter=self.current_adapter(b.owner_user_id)
                        if adapter is None or not self.claims.permits_adapter(adapter):continue
                        self._recovered("claim:"+b.account_uid)
                    except Exception as exc:
                        self._failed("claim:"+b.account_uid,exc)
                        continue
                self.request_context(adapter)
                self._consume_friends(directory,client,adapter)

    def _client_snapshot(self):
        config,auth,factory=self.config,self.auth,self._factory
        return lambda path:factory(path) if factory else connection_client(config,auth,path=path)

    def _prune_retention(self, directory):
        if self.clock()-self._last_archive_prune<3600:return
        # Cleanup is independent of current account selection and cannot
        # suppress directory intake when a stale file is unavailable.
        self._last_archive_prune=self.clock()
        try:
            from .download_retention import prune_known_downloads
            directory.archive_old_inputs(limit=50)
            cleaned=prune_known_downloads(self.root,directory_root=directory.path.parent.parent,
                now=self.clock(),after=self._retention_after,file_limit=8,row_limit=100)
            self._retention_after=cleaned['next']
            self.download_retention={**cleaned,"state":"attention" if cleaned['errors'] or cleaned['protected'] else "ok"}
            if cleaned['errors']:self.errors['download_retention']='DOWNLOAD_CLEANUP_INCOMPLETE'
            else:self._recovered('download_retention')
        except Exception as exc:
            self.download_retention={"retention_days":30,"state":"error","at":self.clock(),"code":type(exc).__name__}
            self._failed('download_retention',exc,'DOWNLOAD_CLEANUP_FAILED')

    def _consume_directory(self, directory, keys, client):
        # Institution lock covers consumption; per-account business adapters retain
        # their independent source journals and are consumed by the existing Inbox.
        try:
            with account_lock(str(directory.path)+'.consume',keys.binding('directory','directory'),blocking=False):
                for path in (DIRECTORY_PATH,ORGANIZATION_PATH):
                    try:directory.consume(client(path),limit=100);self._recovered(path)
                    except Exception as exc:self._failed(path,exc)
        except BlockingIOError:pass # Another application owns this shared intake round.

    def _consume_friends(self, directory, client, adapter):
        wb,uid=adapter.binding.workbench_id,adapter.binding.account_uid;pair=(wb,uid)
        if self.clock()-self._last_friends.get(pair,0)<10:return
        self._last_friends[pair]=self.clock()
        try:directory.consume(client(account_paths(wb,uid)["friends_path"]),limit=50);self._recovered(str(pair))
        except Exception as exc:self._failed(str(pair),exc)

    def start(self):
        if not self.background_enabled:return
        if self._thread and self._thread.is_alive():return
        if not self.configured:return
        if not self._configuration_current():raise ValueError('INSTITUTION_CONFIG_STALE')
        if not self.changing and self._binding_keys_changed():
            from .institution_transition import ConfigTransition
            transition=ConfigTransition(self.path,self.repository,lock_dir=self.root/'config-locks')
            with transition.locked():
                transition.recover()
                self._adopt_disk_configuration(restart=False)
        lease=account_lock(self.state/"directory-consumer",self.keys.binding("institution-directory","directory"),blocking=False)
        lease.__enter__();self._lease=lease
        try:
            self.restore();self._stop.clear()
            def run():
                while not self._stop.is_set():
                    try:self.tick();self._recovered("runtime")
                    except Exception as exc:self._failed("runtime",exc,type(exc).__name__)
                    self._stop.wait(1)
            self._thread=threading.Thread(target=run,name="institution-file-directory",daemon=True);self._thread.start()
        except BaseException:self._lease.__exit__(None,None,None);self._lease=None;raise

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)
            if self._thread.is_alive():raise RuntimeError("机构目录取件正在完成持久化，请稍后停止")
        if self._lease:self._lease.__exit__(None,None,None);self._lease=None

    def settings_status(self, owner):
        binding=self.repository.binding_for(owner) or {}
        revision=hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.is_file() else ""
        applied=bool(self.configured and self._thread and self._thread.is_alive()
            and revision==self.applied_revision and self._auth_current() and self._tls_current() and not self.errors.get("configuration"))
        note="机构目录共享，当前工作台一次选择一个企点号。"
        if self.errors.get("configuration"):
            note="配置已保存，但运行加载失败，请检查状态目录并重新保存重试。"
        elif binding and self.configured and getattr(self.transport.adapters.get((owner,binding['account_uid'],'oss')),'transport_renewal_pending',False):
            note="机构凭据已续期，等待采集端确认后恢复发送。原凭据的未决指令保留在人工对账中。"
        return {**{k:self.config[k] for k in TLS_FIELDS if self.config and k in self.config},"configured":self.configured,"backend":"file_gateway","contract":CONTRACT,"base_url":self.config.get("base_url","") if self.config else "","credentials_set":self.auth is not None,"background_enabled":self.background_enabled,"revision":revision,"applied":applied,"account_uid":binding.get("account_uid"),"workbench_id":binding.get("workbench_id"),"download_retention":dict(self.download_retention),"note":note}

    @staticmethod
    def _origin(base):
        url=urlsplit(base)
        return url.scheme.lower(),url.hostname,url.port or 443,url.path.rstrip('/')

    @classmethod
    def _credential_tags(cls, config, keys):
        return {'relay_origin':list(cls._origin(config['base_url'])),
                'relay_wire_tag':hashlib.sha256(b'institution-wire-v1'+keys.sign_key).hexdigest()}

    @classmethod
    def _file_watermarks(cls,config):
        return tuple((field,cls._file_stamp(Path(config[field]).stat())) for field in TLS_FIELDS if config.get(field))

    @classmethod
    def _checked_tls_client(cls,config,auth):
        # Bracket ssl's actual reads of the certificate, private key and CA. The hot
        # path later compares filesystem identity only; it never re-reads a PEM file.
        try:
            before=cls._file_watermarks(config)
            client=connection_client(config,auth,path=DIRECTORY_PATH)
            if before!=cls._file_watermarks(config):
                raise ValueError('证书已变化，请重新验证')
        except OSError:
            raise ValueError('证书文件不可读取，请检查路径后重试') from None
        return client,before

    def _candidate(self, body):
        if not isinstance(body,dict) or set(body)-{"base_url","config_yaml","expected_revision",*TLS_FIELDS}:raise ValueError("只允许服务地址和机构凭据，不允许编辑路径")
        config=dict(self.config or {"contract":CONTRACT,"base_url":"https://its-relay.yingmi.cn"})
        base=body.get("base_url",config.get("base_url",""));text=body.get("config_yaml","")
        if not isinstance(base,str) or len(base)>2048 or not isinstance(text,str):raise ValueError("机构连接配置格式无效")
        config["base_url"]=base.strip().rstrip("/")
        self._check_target(config["base_url"])
        for field in TLS_FIELDS:
            if field in body:config[field]=body[field]
        config=resolve_tls_files(config,self.path.parent)
        if urlsplit(base).hostname!=config.get("hostname"):config.pop("addresses",None);config.pop("hostname",None)
        try:
            if self.configured and self._origin(config['base_url'])!=self._origin(self.config['base_url']) and not text.strip():
                raise ValueError('变更网关地址或端口须明确提供该网关凭据（包括变更基础路径）')
            auth=GatewayAuth.from_yaml(text) if text.strip() else self.auth
            if auth is None:raise ValueError("首次配置需要有效key和16字节sm4_key")
            client,material=self._checked_tls_client(config,auth)
        except FileGatewayError as exc:
            raise ValueError("文件中转配置无效："+exc.code) from None
        return config,auth,client,material

    def _check_target(self, base):
        parts=urlsplit(base)
        try:port=parts.port
        except ValueError:raise ValueError("机构网关地址端口无效") from None
        if not parts.hostname or port==0 or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
            raise ValueError("机构网关须为不含凭据、查询参数且端口合法的 HTTPS 地址")
        current=urlsplit(self.config["base_url"]).hostname if self.config else None
        try:check_host(parts.hostname,current,'XUNJIA_INSTITUTION_ALLOWED_HOSTS','INSTITUTION_GATEWAY_TARGET_NOT_PERMITTED')
        except ValueError:raise ValueError("机构网关地址不能指向本机、链路本地或保留地址；如确属部署网关请加入XUNJIA_INSTITUTION_ALLOWED_HOSTS") from None

    def settings_test(self, owner, body):
        with self._lock:
            if self.configured and not self._configuration_current():
                raise ValueError('机构连接配置或凭据已变化，请重新保存配置')
            _,_,client,_=self._candidate(body)
        try:
            n=client.pending()
            return {"passed":True,"connected":True,"saved":False,"steps":[{"name":"机构目录连接","ok":True,"detail":"认证通过，待取文件数量 "+str(n)+"；未上传、未下载"}]}
        except FileGatewayError as exc:return {"passed":False,"connected":False,"saved":False,"steps":[{"name":"机构目录连接","ok":False,"detail":exc.code}]}

    def _apply_saved_settings(self, owner):
        try:
            revision=hashlib.sha256(self.path.read_bytes()).hexdigest()
            if self.applied_revision!=revision or self.errors.get("configuration"):
                self.load()
            self.start()
        except Exception as exc:
            # Configuration is committed; do not report an unsaved draft or expose
            # database/filesystem exception text that may contain private values.
            self._failed("configuration",exc,"INSTITUTION_CONFIG_LOAD_FAILED")
            return {**self.settings_status(owner),"saved":True,"applied":False,
                    "error_code":"INSTITUTION_CONFIG_LOAD_FAILED"}
        self._recovered("configuration")
        return {**self.settings_status(owner),"saved":True}

    def settings_save(self, owner, body):
        from .institution_transition import ConfigTransition
        transition=ConfigTransition(self.path,self.repository,lock_dir=self.root/'config-locks')
        with transition.locked():
            recovered=transition.recover()
            disk_revision=hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.exists() else ''
            changed=bool(recovered or disk_revision!=self.applied_revision)
            if not changed and self.configured:changed=not self._auth_current()
            if changed or self._binding_keys_changed():
                self._adopt_disk_configuration()
            return self._settings_save(owner,body,transition)

    def _adopt_disk_configuration(self, *, restart=True):
        # A concurrent writer may have already committed both the routing change and
        # the business transaction. Classify each surviving binding before restoring it.
        with self._lock:
            self.changing=True
        try:
            self.close()
            with self._tick_lock:
                with self._lock:
                    self.transport.adapters={}
                    self.config=self.auth=self.keys=None
                    self.applied_revision=''
                    if not self.path.exists():return
                    self.load()
                tags=self._credential_tags(self.config,self.keys)
                with self.repository.db.transaction(write=False) as tx:
                    bound=tx.execute('SELECT 1 FROM xj2_binding LIMIT 1').fetchone()
                if bound:
                    with self.repository.db.transaction() as tx:
                        if not self._configuration_current():raise ValueError('INSTITUTION_CONFIG_STALE')
                        rows=tx.execute('SELECT owner_id,workbench_id,account_uid,config_json FROM xj2_binding'
                                        + (' FOR UPDATE' if tx.mysql else '')).fetchall()
                        retired,rotated=[],[]
                        for row in rows:
                            prefs=json.loads(row['config_json'])
                            tenant=prefs.get('relay_institution_id')
                            if prefs.get('relay_contract')!=CONTRACT:continue
                            origin=prefs.get('relay_origin')
                            key_tag=prefs.get('relay_wire_tag')
                            if tenant!=self.keys.institution_id or (origin is not None and origin!=tags['relay_origin']):
                                retired.append(row['owner_id'])
                            elif origin is None or key_tag!=tags['relay_wire_tag']:
                                rotated.append(row)
                        if retired:self._retire_all_workspaces(tx,owners=retired)
                        if rotated:self._rotate_wire_epoch(tx,uuid.uuid4().hex,tags,bindings=rotated)
                        if not self._configuration_current():raise ValueError('INSTITUTION_CONFIG_STALE')
                if restart and not self.background_enabled:self.restore()
            if restart:self.start()
            self._recovered('configuration')
        except Exception as exc:
            self._failed('configuration',exc,'INSTITUTION_CONFIG_LOAD_FAILED')
            # Do not accept this disk revision as reconciled on a subsequent save.
            self.applied_revision=''
            raise ValueError('文件中转新配置尚未验证或应用，请稍后重新保存') from None
        finally:
            with self._lock:self.changing=False

    def _settings_save(self, owner, body, transition):
        with self._lock:
            if not isinstance(body,dict):raise ValueError('机构连接配置格式无效')
            raw=self.path.read_bytes() if self.path.exists() else b''
            revision=hashlib.sha256(raw).hexdigest() if raw else ''
            if body.get('expected_revision','')!=revision:raise ValueError('机构配置已经变化，请刷新后重试')
            config,auth,client,material=self._candidate(body)
            same=(self.configured and config==self.config and auth==self.auth and material==self._tls_material)
            if same:return self._apply_saved_settings(owner)
            self.changing=True
        try:
            # Other readers can observe the pause throughout network verification.
            if self.configured:
                try:client.pending()
                except FileGatewayError as exc:raise ValueError('新通道不可用，原配置未改变：'+exc.code) from None
            auth_path,candidate_path,candidate=self._stage_settings(config,auth)
            try:
                if candidate._tls_material!=material:raise ValueError('证书已变化，请重新验证')
                self.close()
                with self._tick_lock:
                    removed=self._commit_settings(owner,transition,raw,auth_path,candidate_path,candidate)
            finally:
                candidate_path.unlink(missing_ok=True)
                if not os.path.lexists(transition.journal) and (not self.path.exists() or self.path.read_bytes()==raw):
                    auth_path.unlink(missing_ok=True)
            result=self._apply_saved_settings(owner)
        finally:
            with self._lock:self.changing=False
        return {**result,"reset":bool(removed),"note":"已更新配置并归档旧工作区，请选择新工作台与企点号；历史事实和待核对记录保留，不会重发旧任务。" if removed else result.get("note","")}

    def _stage_settings(self, config, auth):
        import yaml
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        auth_path=self.path.parent/("institution-auth-"+uuid.uuid4().hex+".yaml")
        candidate_path=self.path.parent/("candidate-"+uuid.uuid4().hex+".json")
        try:
            atomic_write(auth_path,yaml.safe_dump({"key":auth.key,"sm4_key":auth.sm4_key.decode("utf8")}).encode())
            config["auth_file"]=auth_path.name
            atomic_write(candidate_path,json.dumps(config,ensure_ascii=False,indent=2).encode())
            candidate=InstitutionRuntime(self.repository,self.transport,candidate_path,self.root.parent,clock=self.clock,client_factory=self._factory)
            return auth_path,candidate_path,candidate
        except BaseException as exc:
            candidate_path.unlink(missing_ok=True)
            auth_path.unlink(missing_ok=True)
            if not isinstance(exc,Exception):raise
            logger.warning("机构文件通道候选配置加载失败：%s",type(exc).__name__)
            raise ValueError("新配置加载失败，原配置未改变") from None

    def _commit_settings(self, owner, transition, raw, auth_path, candidate_path, candidate):
        with self._lock:
            if (self.path.read_bytes() if self.path.exists() else b"")!=raw or (self.configured and not self._auth_current()) or not candidate._tls_current():
                raise ValueError("机构配置已经变化，请刷新后重试")
            previous_adapters=dict(self.transport.adapters);removed={};committed=False
            renewal=(self.configured and self.keys.institution_id==candidate.keys.institution_id
                     and self._origin(self.config['base_url'])==self._origin(candidate.config['base_url']))
            try:
                intent=transition.prepare(owner,raw,candidate_path.read_bytes())
                # One DB transaction for all workspaces using this shared gateway.
                with self.repository.db.transaction() as tx:
                    transition.begin(tx,intent)
                    if not renewal:
                        removed=self._retire_all_workspaces(tx)
                    elif self.auth.sm4_key!=candidate.auth.sm4_key:
                        self._rotate_wire_epoch(tx,intent['id'],self._credential_tags(candidate.config,candidate.keys))
                    transition.mark_committed(tx,intent)
                    atomic_write(self.path,candidate_path.read_bytes())
                committed=True
                transition.recover()
                self._discard_unreferenced_auth(auth_path.name)
                self.transport.adapters={}
                self.config,self.auth,self.keys=candidate.config,candidate.auth,candidate.keys
                self.state,self.directory,self.archive=candidate.state,candidate.directory,candidate.archive
                self._auth_path,self._auth_stamp=candidate._auth_path,candidate._auth_stamp
                self._tls_material=candidate._tls_material
                self.applied_revision=hashlib.sha256(self.path.read_bytes()).hexdigest()
                self.errors={};self._last_friends={}
            except BaseException as exc:
                if not committed:
                    # A connection failure while COMMIT returns is ambiguous.
                    # Read the atomic marker before claiming rollback succeeded.
                    try:outcome=transition.recover()
                    except Exception as recovery:
                        self.transport.adapters={}
                        self._failed('configuration',recovery,'INSTITUTION_CONFIG_RECOVERY_REQUIRED')
                        raise ValueError('INSTITUTION_CONFIG_RECOVERY_REQUIRED') from None
                    if outcome!='committed':
                        logger.warning("机构文件通道配置保存已回滚：%s",type(exc).__name__)
                        auth_path.unlink(missing_ok=True)
                        self.transport.adapters=previous_adapters;self.start()
                        raise ValueError("文件中转配置保存失败，原配置与业务未改变") from None
                self.transport.adapters={}
                self._failed('configuration',exc,'INSTITUTION_CONFIG_LOAD_FAILED')
                raise ValueError("新配置已保存，运行加载失败，请重新读取配置后重试") from None
        if not renewal:
            for adapter in previous_adapters.values():
                if isinstance(adapter,InstitutionTransport):
                    try:self.retire_context(adapter)
                    except Exception as exc:self._failed("retired_context",exc,"OLD_CONTEXT_RETIREMENT_FAILED")
        if renewal and not self.background_enabled:self.restore()
        return removed

    def _rotate_wire_epoch(self, tx, epoch, tags, *, bindings=None):
        # A claimed command can already be at the collector. Keep its original identity,
        # receipts and journal frozen. New wire keys must never reissue the old packet.
        if bindings is None:
            bindings=tx.execute('SELECT owner_id,workbench_id,account_uid,config_json FROM xj2_binding'
                                + (' FOR UPDATE' if tx.mysql else '')).fetchall()
        for row in bindings:
            prefs=json.loads(row['config_json'])
            if prefs.get('relay_institution_id')!=self.keys.institution_id:continue
            owner=row['owner_id']
            prefs.update(tags,relay_wire_epoch=epoch,relay_key_confirmation_pending=True)
            tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs),owner))
            review_code='ORIGINAL_WIRE_RECEIPT_REQUIRED'
            unresolved=tx.execute("""SELECT command_id,result_json FROM xj2_command
                WHERE state IN ('PENDING','UNKNOWN') AND thread_id IN
                (SELECT thread_id FROM xj2_thread WHERE owner_id=? AND workbench_id=? AND account_uid=?)"""
                + (' FOR UPDATE' if tx.mysql else ''),(owner,row['workbench_id'],row['account_uid'])).fetchall()
            for command in unresolved:
                evidence=json.loads(command['result_json'])
                if evidence.get('wire_renewal_review'):continue
                evidence['wire_renewal_review']=epoch
                tx.execute("UPDATE xj2_command SET state='UNKNOWN',result_json=? WHERE command_id=?",
                           (json.dumps(evidence),command['command_id']))
                self.repository.audit(tx,owner,'command_reconcile_unavailable',command['command_id'],{'code':review_code})
            tx.execute('UPDATE xj2_owner SET projection_version=projection_version+1 WHERE owner_id=?',(owner,))
            self.repository.audit(tx,owner,'institution_wire_key_renewed',epoch,{'awaiting_collector':True})

    def _retire_all_workspaces(self, tx, *, owners=None):
        from .fresh_state import clear_workspace
        if owners is None:
            owners=[r['owner_id'] for r in tx.execute('SELECT owner_id FROM xj2_binding').fetchall()]
        removed={}
        for who in sorted(owners):
            removed[who]=clear_workspace(tx,who,clock=self.repository.clock)
            tx.execute('UPDATE xj2_owner SET projection_version=projection_version+1 WHERE owner_id=?',(who,))
            tx.execute('DELETE FROM xj2_binding WHERE owner_id=?',(who,))
        return removed

    def _discard_unreferenced_auth(self, current):
        """Committed and recovered: older generated credential copies are no longer recoverable state."""
        for path in self.path.parent.iterdir():
            if path.name!=current and _AUTH_FILE.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                try:path.unlink()
                except OSError as exc:self._failed('auth_cleanup',exc,'INSTITUTION_AUTH_CLEANUP_FAILED')

class InstitutionSettings:
    def __init__(self, runtime):self.runtime=runtime
    def _configured_runtime(self):
        if self.runtime is None:raise ValueError('机构文件通道未配置状态目录；请配置XUNJIA_STATE_DIR后重启服务')
        return self.runtime
    def status(self, owner):
        if self.runtime is None:
            return {'configured':False,'backend':'file_gateway','contract':CONTRACT,
                    'base_url':'','credentials_set':False,'background_enabled':False,'revision':'','applied':False,
                    'account_uid':None,'workbench_id':None,
                    'note':'机构文件通道未配置状态目录；请配置XUNJIA_STATE_DIR后重启服务'}
        return self.runtime.settings_status(owner)
    def save(self, owner, body):return self._configured_runtime().settings_save(owner,body)
    def test(self, owner, body):return self._configured_runtime().settings_test(owner,body)
