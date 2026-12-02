"""Current institutional collector for guarded Qidian and WeChat native channels."""
from __future__ import annotations
import asyncio
import hashlib
from pathlib import Path
import sqlite3
import time
from .institution_snapshots import OrganizationPublicationError, SnapshotPublisher, publication_error
from .institution_sync import InstitutionAccountSync
from .xunjia_v22 import XunjiaV22Host
from ..wechat_uplink import WechatUplinkPaused, wechat_uplink

STOP_TIMEOUT_SECONDS = 125


class _ActiveNativeAccounts:
    """Give the native port the same live source set as host reconciliation.

    Resolve on every read so stopped historical slots cannot shadow their
    replacement. Keep duplicate active identities for the port to reject,
    and delegate persistence and epoch checks to the original Store.
    """
    def __init__(self, store, expected_slot=None):
        self._store = store
        self._expected_slot = expected_slot

    def list_accounts(self, **kwargs):
        rows = [row for row in self._store.list_accounts(**kwargs)
                if row.get("enabled", True) and not row.get("deleted_ms")
                and row.get("state") in ("running", "degraded")]
        if self._expected_slot is not None and not any(
                (row["id"], str(row.get("self_uid") or "")) == self._expected_slot for row in rows):
            return []
        return rows

    def __getattr__(self, name):
        return getattr(self._store, name)


class InstitutionAccountHost(XunjiaV22Host):
    uplink_gate = None

    def _canonical_out(self, data):
        project = getattr(self.ledger, "outbound_fact", None)
        return super()._canonical_out(project(data) if callable(project) else data)

    def _reconcile(self, command):
        if self.port.channel == "qidian" and self.port._private(command):
            # A query is local and cannot touch the device or transfer a
            # receipt. The enclosing original ledger has already checked the
            # command fingerprint. A later account generation may be online.
            return self.port.native_reconcile(command)
        return super()._reconcile(command)

    def _downlink_once(self):
        recovery_error = None
        if self.port.channel == "qidian" and self._publication_ready() and hasattr(self.bridge, "recover_originals"):
            try:
                self.bridge.recover_originals(self)
            except (ValueError, KeyError, OSError, sqlite3.Error):
                recovery_error = "ORIGINAL_RECEIPT_RECOVERY_PENDING"
        result = super()._downlink_once()
        if recovery_error:
            result["errors"].append(recovery_error)
        return result

    def _network_publication(self, operation, *args):
        # Media outboxes retain the original chunks/fingerprint until sent.
        if self.uplink_gate is not None and not self.uplink_gate.enabled():
            return
        try:
            return super()._network_publication(operation, *args)
        except WechatUplinkPaused:
            return

    async def stop(self):
        try:
            await super().stop()
        except asyncio.TimeoutError:
            # The parent reports its bound to the caller; this task still owns the native worker.
            worker=self._worker
            if worker is None:raise
            await asyncio.shield(worker)
            await super().stop()

    def _source_ready(self):
        return self.owns_generation() and super()._source_ready()

    def permission(self, command):
        return self.online_guard() and super().permission(command)
    def _send(self, command):
        from server.file_gateway_transport import require_collector_ready
        require_collector_ready(self.owns_generation)
        if not self.online_guard():return {"status":"failed","evidence":"collector-account-offline"}
        return super()._send(command)


class InstitutionCollectorHost(InstitutionAccountSync):
    def __init__(self, *, store,bus,loop,keys,config,settings,data_dir,legacy_inbox_disabled,
                 friends_provider,organization_provider,clock=time.time,client_factory=None,host_factory=None,history_provider=None,presence_provider=None,media_provider=None,capture_refresher=None):
        from relay.file_gateway_connection import connection_client
        self.store,self.bus,self.loop=store,bus,loop; self.keys=keys; self.config=config
        self.settings=settings; self.workbench=settings.workbench_id; self.clock=clock
        self.data_dir=Path(data_dir)
        self.legacy_inbox_disabled=legacy_inbox_disabled
        self.friends_provider=friends_provider; self.organization_provider=organization_provider
        self.client=client_factory or (lambda path:connection_client(config,config["auth"],path=path))
        self.root=Path(data_dir)/"institution-path-v1"/keys.institution_id/self.workbench
        self.publisher=SnapshotPublisher(self.root,keys,self.workbench,config["workbench_name"],self.client,clock=clock)
        self._factory=host_factory; self.hosts={}; self.active=False; self._tasks=[]; self._lease=None
        self._stop_task=None;self._starting=None;self._accounts_lock=asyncio.Lock()
        self._wake=asyncio.Event(); self._contacts_wake=asyncio.Event(); self.errors={}
        self.retention_errors={}
        self.last_directory_at=0; self.applied_revision=None
        self.media_provider=media_provider
        self.history_provider=history_provider; self.histories={}; self._history_wake=asyncio.Event(); self._history_next=0
        self.presence_provider=presence_provider;self.presence={};self._presence_wake=asyncio.Event();self._identity_candidates={}
        self.capture_refresher=capture_refresher;self.capture=None
    @classmethod
    async def from_settings(cls,settings,**kwargs):
        from relay.file_gateway import GatewayAuth
        from relay.gateway_paths import InstitutionKeys,CONTRACT
        public,secrets=await settings._prepare({})
        auth=GatewayAuth(secrets["key"],secrets["sm4_key"].encode("utf8"))
        config={**public,"auth":auth,"contract":CONTRACT}
        return cls(settings=settings,keys=InstitutionKeys.from_auth(auth),config=config,**kwargs)
    def _running(self,lease):
        return lease is not None and self._lease is lease and self.active

    def _make_host(self,row):
        if self._factory:return self._factory(row)
        from relay.gateway_paths import account_paths
        from relay.collector_bridge import CollectorBridge
        from .institution_native_port import InstitutionNativePort
        from server.receiver_ledger import ReceiverLedger
        from server.institution_transport import InstitutionTransport
        from relay.protocol import ProtocolError
        from .retention import HOST_FILES, load_host_owner, register_host_owner, probe_host_root
        from .capture import _capture_path_identity
        uid=str(row["self_uid"]);channel=row["channel"];binding=self.keys.binding(self.workbench,uid,channel=channel)
        identity=getattr(self.store,"native_identity",lambda _:{})(row["id"])
        scope = SnapshotPublisher.account_key(uid, channel)
        root=self.root/"accounts"/hashlib.sha256(scope.encode()).hexdigest()
        if identity.get("epoch",0):root=root/"epochs"/str(identity["epoch"])
        retained=load_host_owner(self.store,self.data_dir,root)
        legacy_proof=None; legacy_error=None
        if retained is None and root.exists():
            try:legacy_proof=probe_host_root(root,binding)
            except (OSError,ValueError,sqlite3.Error) as exc:
                legacy_error=str(exc) if isinstance(exc,ProtocolError) else type(exc).__name__
        if not root.exists():
            # Initialize only this new account root privately. Existing roots
            # are never chmod'ed to manufacture retention ownership.
            root.mkdir(parents=True,mode=0o700)
            _capture_path_identity(root,directory=True,persistent=False)
            for name in HOST_FILES:
                (root/name).touch(mode=0o600,exist_ok=False)
        paths=account_paths(self.workbench,uid,channel=channel)
        ledger_type, bridge_type, transport_type = ReceiverLedger, CollectorBridge, InstitutionTransport
        if channel == "qidian":
            from .institution_receiver import QidianCollectorBridge, QidianReceiverLedger, QidianTransport
            ledger_type, bridge_type, transport_type = QidianReceiverLedger, QidianCollectorBridge, QidianTransport
        ledger=ledger_type(root/"receiver.sqlite3",binding,clock=self.clock)
        args = (binding, self.client(paths["downlink_path"]), self.client(paths["uplink_path"]), root/"publication.sqlite3")
        options = dict(role="collector", institution_owner=self.keys.owner_id, clock=self.clock)
        gate = None
        if channel == "wechat":
            from .wechat_transport import WechatAccountTransport
            gate = wechat_uplink(self.store, row["id"], uid)
            adapter = WechatAccountTransport(*args, gate=gate, **options)
        else:
            adapter = transport_type(*args, **options)
        accounts = _ActiveNativeAccounts(self.store, (row["id"], uid) if channel == "wechat" else None)
        port=InstitutionNativePort(binding=binding,store=accounts,bus=self.bus,loop=self.loop,clock=self.clock,account_id=row["id"],
                                   legacy_inbox_disabled=self.legacy_inbox_disabled,execution_permission=ledger.permission,
                                   identity_epoch=identity.get("epoch",0))
        bridge=bridge_type(ledger=ledger,adapters={"oss":adapter},native_send=port.native_send,native_reconcile=port.native_reconcile)
        host=InstitutionAccountHost(store=self.store,bus=self.bus,loop=self.loop,binding=binding,bridge=bridge,port=port,state_path=root/"host.sqlite3",legacy_inbox_disabled=self.legacy_inbox_disabled,media_provider=self.media_provider)
        if channel == "qidian":
            native_adapter = getattr(self.bus, "adapters", {}).get(channel)
            host.progress["private_atomic_commit"] = ("available" if getattr(native_adapter, "atomic_private_available", False)
                                                       else "unavailable")
        host._load_intake_faults()
        host._replay_ready=False
        pair=(row["id"],uid);lease=self._lease
        host.owns_generation=lambda:self._running(lease) and self.hosts.get(pair) is host
        host.online_guard=lambda:host.owns_generation() and self.online(*pair)
        adapter.manifest_handler=lambda data:self._sync_request(lease,pair,host,data)
        host.uplink_gate = gate
        host.retention_owner=None
        try:
            if legacy_error:
                raise ProtocolError(legacy_error)
            if legacy_proof is not None and probe_host_root(root,binding)!=legacy_proof:
                raise ProtocolError("HOST_RETENTION_FILE_CHANGED")
            owner=retained or register_host_owner(self.store,self.data_dir,root,account=row,
                institution_id=self.keys.institution_id,owner_user_id=binding.owner_user_id,
                workbench_id=self.workbench,epoch=identity.get("epoch",0),
                publication_scope=adapter.store.scope,receiver_scope=ledger.scope,now=self.clock())
            owner.validate()
            adapter.store.scrub_replica_bodies(owner_scope=owner.owner_scope("publication.sqlite3"),
                source_deadlines={},now=self.clock(),limit=1)
            ledger.scrub_replica_bodies(owner_scope=owner.owner_scope("receiver.sqlite3"),
                source_deadlines={},now=self.clock(),limit=1)
            owner.prepare()
            host.retention_owner=owner
            self.retention_errors.pop(row["id"],None)
        except (OSError,ValueError,sqlite3.Error) as exc:
            if retained is not None:
                raise
            self.retention_errors[row["id"]]=str(exc) if isinstance(exc,ProtocolError) else type(exc).__name__
        if self.history_provider is not None and channel == "qidian":
            from .history_publish import NativeHistoryPublisher
            self.histories[(row["id"],uid)]=NativeHistoryPublisher(root/"native-history",self.history_provider(row),adapter,clock=self.clock)
        return host
    def observe(self, **event):
        if not self._running(self._lease):return
        if event.get("channel") in ("qidian","wechat") and event.get("event")=="message":
            for pair,host in list(self.hosts.items()):
                if pair[0]==event.get("account_id"):host.observe(**event)
        if event.get("event") in ("account_state","account_created","account_deleted","account_updated"):
            self.loop.call_soon_threadsafe(self._wake.set)
            self.loop.call_soon_threadsafe(self._contacts_wake.set)
    def get_session_reset_status(self,account_id):
        from relay.gateway_paths import OFFLINE_SECONDS
        for pair,host in list(self.hosts.items()):
            if pair[0]!=account_id:continue
            data=host.get_session_reset_status(account_id)
            if data is None:return None
            now=self.clock();native=self.presence.get(pair,{})
            state=native.get("state","unknown")
            if (state not in ("online","offline") or not 0<=now-native.get("checked_at",0)<OFFLINE_SECONDS
                    or (state=="online" and not 0<=now-native.get("confirmed_at",0)<OFFLINE_SECONDS)):
                state="unknown"
            relevant={"directory","directory_shutdown","contacts:"+pair[1],"history:"+pair[1],"presence:"+pair[1]}
            channel={"native_state":state,"native_checked_at":native.get("checked_at"),
                "heartbeat_published_at":self.last_directory_at or None,
                "heartbeat_fresh":bool(self.last_directory_at and 0<=now-self.last_directory_at<OFFLINE_SECONDS),
                "intake_ready":bool(host._active and host._intake_ok),
                "errors":{k:v for k,v in self.errors.items() if k in relevant}}
            return {**data,"channel_status":channel}
        return None
    async def _capture_loop(self):
        while self.active:
            try:
                await asyncio.to_thread(self.capture.tick)
                if self.capture.error:self.errors["capture"]=self.capture.error
                else:self.errors.pop("capture",None)
            except Exception as exc:self.errors["capture"]=type(exc).__name__
            # Capture has its own durable outbox; no receiver/control wakeups.
            if self.active:await asyncio.sleep(2)
    async def start(self):
        if self._lease is not None:
            if not self.active:raise RuntimeError("COLLECTOR_STOP_IN_PROGRESS")
            await asyncio.shield(self._starting)
            return
        if not self.legacy_inbox_disabled():raise RuntimeError("legacy_xunjia_inbox_must_be_disabled")
        from server.receiver_ledger import account_lock
        lease=account_lock(self.root/"collector-worker",self.keys.binding(self.workbench,"directory"),blocking=False)
        lease.__enter__();self._lease=lease;self.active=True
        self.settings.state="starting";self.errors.pop("shutdown",None)
        self._stop_task=None
        self._starting=asyncio.create_task(self._begin(lease),name="institution-start")
        try:await asyncio.shield(self._starting)
        except BaseException:
            if self._running(lease):await self.stop()
            raise

    async def _begin(self,lease):
        await self.reconcile_accounts()
        if not self._running(lease):raise RuntimeError("COLLECTOR_START_INTERRUPTED")
        self._wake.set();self._contacts_wake.set()
        self._tasks=[asyncio.create_task(self._presence_loop(),name="institution-presence"),asyncio.create_task(self._contacts_loop(),name="institution-contacts")]
        if self.history_provider is not None:self._tasks.append(asyncio.create_task(self._history_loop(),name="institution-native-history"))
        if self.presence_provider is not None:self._tasks.append(asyncio.create_task(self._native_presence_loop(),name="institution-native-presence"))
        import os
        if os.environ.get("QTRADE_WECHAT_CAPTURE_GRANTS"):
            from .capture import WechatCaptureCoordinator
            self.capture=WechatCaptureCoordinator(self,refresher=self.capture_refresher)
            self._tasks.append(asyncio.create_task(self._capture_loop(),name="institution-wechat-capture"))
        saved=self.settings.saved();self.applied_revision=saved["revision"] if saved else None
        self.settings.state="running";self.settings.applied_revision=self.applied_revision

    async def stop(self):
        lease=self._lease
        if lease is None:return
        self.active=False;self.settings.state="stopping"
        self._wake.set();self._contacts_wake.set();self._history_wake.set();self._presence_wake.set()
        task=self._stop_task
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task=self._stop_task=asyncio.create_task(self._stop(lease),name="institution-stop")
        try:await asyncio.wait_for(asyncio.shield(task),timeout=STOP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            self.errors["shutdown"]="COLLECTOR_STOP_TIMEOUT"
            raise

    async def _stop(self,lease):
        peers=tuple(self.hosts.values())
        stops=asyncio.gather(*(host.stop() for host in peers),return_exceptions=True)
        await asyncio.gather(self._starting,*self._tasks,return_exceptions=True)
        results=list(await stops)
        async with self._accounts_lock:
            # Startup can finish after its first stop request. Wait for that worker too.
            late=[host for host in self.hosts.values() if host not in peers or host._active]
            results.extend(await asyncio.gather(*(host.stop() for host in late),return_exceptions=True))
        if any(isinstance(result,BaseException) for result in results):
            self.errors["shutdown"]="COLLECTOR_WORKER_STOP_FAILED"
            raise RuntimeError("COLLECTOR_WORKER_STOP_FAILED")
        if self.bus is not None:
            while any(not self.bus.account_quiescent(aid) for aid,_ in self.hosts):
                await asyncio.sleep(.05)
        try:await asyncio.to_thread(self.publisher.directory,self.directory_rows())
        except Exception:
            self.errors["directory_shutdown"]="OFFLINE_SNAPSHOT_NOT_UPLOADED"
            raise RuntimeError("OFFLINE_SNAPSHOT_NOT_UPLOADED") from None
        self.errors.pop("shutdown",None);self.errors.pop("directory_shutdown",None)
        self.hosts.clear();self.histories.clear();self.presence.clear();self._identity_candidates.clear()
        self.last_directory_at=0;self._tasks.clear();self._starting=None
        lease.__exit__(None,None,None);self._lease=None
        self.settings.state="stopped"
    def status(self):
        current = {row["id"]: row for row in self.rows()}
        channels = {aid: row["channel"] for aid, row in current.items()}
        return {"contract":self.config["contract"],"active":self.active,"state":self.settings.state,"workbench_id":self.workbench,
                "applied_revision":self.applied_revision,"last_directory_at":self.last_directory_at,
                "account_workers":len(self.hosts),"errors":dict(self.errors),
                "collector_progress":{aid:dict(getattr(host,"progress",{})) for (aid,_),host in self.hosts.items()},
                "retention_errors":dict(self.retention_errors),
                "history":{uid:h.status() for (_,uid),h in self.histories.items()},
                **({"capture":self.capture.status()} if getattr(self,"capture",None) is not None else {}),
                "native_presence":{SnapshotPublisher.account_key(uid,channels[aid]):
                    {**value,"channel":channels[aid],"account_uid":uid}
                    for (aid,uid),value in self.presence.items()
                    if aid in current and str(current[aid].get("self_uid") or "") == uid}}
