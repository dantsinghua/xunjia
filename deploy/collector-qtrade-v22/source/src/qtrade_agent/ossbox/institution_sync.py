import asyncio
import uuid
import re
from .institution_snapshots import SnapshotPublisher, publication_error

async def _wait_for_wake(event, timeout):
    try: await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError: pass

class InstitutionAccountSync:
    def rows(self):
        from relay.protocol import token,ProtocolError
        result=[]
        rows = [row for channel in ("qidian", "wechat") for row in self.store.list_accounts(channel=channel)
                if row.get("channel") == channel]
        for row in rows:
            if row.get("deleted_ms") or not row.get("enabled",True) or not row.get("self_uid"):continue
            try:token(str(row["self_uid"]));token(row["id"])
            except ProtocolError:continue
            result.append(row)
        return result
    def online(self, aid, uid):
        candidates=[r for r in self.rows() if r["state"] in ("running","degraded")]
        rows=[r for r in candidates if r["id"]==aid and str(r["self_uid"])==uid]
        if rows:rows=[r for r in candidates if r["channel"]==rows[0]["channel"] and str(r["self_uid"])==uid]
        native=self.presence.get((aid,uid),{})
        confirmed=(self.presence_provider is None or (native.get("state")=="online" and 0<=self.clock()-native.get("confirmed_at",0)<60))
        return bool(confirmed and self.active and len(rows)==1 and rows[0]["id"]==aid and rows[0]["state"] in ("running","degraded"))
    def _sync_request(self,lease,pair,host,data):
        from relay.gateway_paths import CONTRACT
        from relay.protocol import ProtocolError
        def require_owner():
            if not self._running(lease) or self.hosts.get(pair) is not host or not host._active:
                raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
        require_owner()
        uid=pair[1];channel=host.ledger.binding.channel
        p=data["payload"]
        if p.get("contract")==CONTRACT and p.get("op")=="activate_context":
            challenge=p.get("renewal_challenge")
            if "renewal_challenge" in p and (not isinstance(challenge,str) or not re.fullmatch("[0-9a-f]{32}",challenge)):
                from server.receiver_ledger import ContextShapeError
                raise ContextShapeError("CONTEXT_RENEWAL_CHALLENGE_INVALID")
            adapter=host.bridge.adapters["oss"]
            highwater=adapter.store.source_highwater
            require_owner()
            state=host.ledger.activate_context(p.get("context_id"),p.get("context_version"),
                published_source_highwater=highwater)
            require_owner()
            if challenge:state={**state,"renewal_challenge":challenge}
            adapter.publish_manifest({"contract":CONTRACT,"op":"context_ready",**state})
            organization = False
        elif p.get("contract")==CONTRACT and p.get("op")=="sync_contacts" and type(p.get("organization",False)) is bool:
            organization = p.get("organization", False)
        else:
            raise ProtocolError("COLLECTOR_SYNC_REQUEST_UNSUPPORTED")
        require_owner()
        self.publisher.request_sync(SnapshotPublisher.account_key(uid,channel),organization)
        self.loop.call_soon_threadsafe(self._contacts_wake.set)
    async def reconcile_accounts(self):
        lease=self._lease
        async with self._accounts_lock:
            if self._running(lease):await self._reconcile_accounts(lease)

    async def _reconcile_accounts(self,lease):
        rows=self.rows(); groups={}
        for row in rows:
            if row["state"] in ("running","degraded"):
                groups.setdefault((row["channel"],str(row["self_uid"])),[]).append(row)
        wanted={(group[0]["id"],str(group[0]["self_uid"])):group[0] for group in groups.values() if len(group)==1}
        blocked=set()
        for pair in list(self.hosts):
            if pair not in wanted:
                host=self.hosts[pair]
                channel=getattr(getattr(getattr(host,"ledger",None),"binding",None),"channel",None)
                if channel is None:
                    channel=next((r["channel"] for r in rows if (r["id"],str(r["self_uid"]))==pair),None)
                try:await host.stop()
                except Exception as exc:
                    self.errors[pair[0]]=type(exc).__name__;blocked.add((channel,pair[1]))
                    continue
                if not self._running(lease):return
                if self.hosts.get(pair) is host:
                    self.hosts.pop(pair);self.histories.pop(pair,None);self.errors.pop(pair[0],None)
                else:blocked.add((channel,pair[1]))
        for pair,row in wanted.items():
            if not self._running(lease):return
            if (pair in self.hosts or (row["channel"],pair[1]) in blocked
                    or (None,pair[1]) in blocked or not self.online(*pair)):continue
            try:
                host=self._make_host(row)
                self.hosts[pair]=host
                try:await host.start()
                except BaseException:
                    await host.stop()
                    self.hosts.pop(pair,None);self.histories.pop(pair,None)
                    raise
                if not self._running(lease):
                    await host.stop()
                    return
                self.publisher.request_sync(SnapshotPublisher.account_key(pair[1],row["channel"]),False); self.errors.pop(pair[0],None)
            except Exception as exc:self.errors[pair[0]]=type(exc).__name__
    def directory_rows(self):
        from relay.gateway_paths import account_paths
        groups={}
        for row in self.rows():groups.setdefault((row["channel"],str(row["self_uid"])),[]).append(row)
        result=[]
        for (channel,uid),rows in sorted(groups.items()):
            active=[r for r in rows if r["state"] in ("running","degraded")]
            row=min(active or rows,key=lambda r:r["id"]);host=self.hosts.get((row["id"],uid))
            online=bool(len(active)==1 and self.online(row["id"],uid) and host and host._active and host._intake_ok)
            result.append({"account_id":row["id"],"account_uid":uid,"channel":channel,
                "account_nick":row.get("self_nick") or row.get("label") or uid,"online":online,
                "capabilities":["negotiation-v22-watermark","negotiation-v22-session-reset","negotiation-v22-fresh-context"] if online else [],
                "paths":account_paths(self.workbench,uid,channel=channel)})
        return result
    async def _presence_loop(self):
        from relay.gateway_paths import HEARTBEAT_SECONDS
        while self.active:
            changed=self._wake.is_set();self._wake.clear()
            try:
                await self.reconcile_accounts()
                if not self.active:return
                if changed or self.clock()-self.last_directory_at>=HEARTBEAT_SECONDS:
                    self.publisher.name=self.settings.view()["workbench_name"]
                    await asyncio.to_thread(self.publisher.directory,self.directory_rows())
                    self.last_directory_at=self.clock();self.errors.pop("directory",None)
            except Exception as exc:self.errors["directory"]=publication_error(exc)
            await _wait_for_wake(self._wake, 1)
    def metadata_once(self):
        lease=self._lease
        if not self._running(lease):return
        pending={r["uid"]:r for r in self.publisher.pending_sync()}
        rows=[r for r in self.rows() if self.online(r["id"],str(r["self_uid"]))]
        org_due=self.clock()-self.publisher.last("organization:organization")>=86400
        for row in rows:
            uid=str(row["self_uid"]);channel=row["channel"];key=SnapshotPublisher.account_key(uid,channel);request=pending.get(key);need_org=bool(request and request["organization"])
            try:
                if request or self.clock()-self.publisher.last("friends:"+key)>=10:
                    contacts=self.friends_provider(row)
                    if not self._running(lease):return
                    self.publisher.friends(uid,contacts,channel=channel)
                if channel=="qidian" and (org_due or need_org):
                    try:book=self.organization_provider(row)
                    except Exception as exc:book={"org_state":getattr(exc,"state","error"),"org_error":getattr(exc,"code",None)}
                    if not self._running(lease):return
                    self.publisher.organization(book);org_due=False
                if not self._running(lease):return
                if request:self.publisher.complete_sync(key,request["requested"],request["generation"])
                self.errors.pop("contacts:"+uid,None)
            except Exception as exc:self.errors["contacts:"+uid]=publication_error(exc)
    async def probe_presence_once(self):
        lease=self._lease
        if self.presence_provider is None or not self._running(lease):return
        semaphore=asyncio.Semaphore(3)
        async def probe(row):
            pair=(row["id"],str(row["self_uid"]))
            if row["state"] not in ("running","degraded"):
                self.presence[pair]={"state":"offline","code":"COLLECTOR_ACCOUNT_OFFLINE","checked_at":self.clock()};return
            async with semaphore:
                try:report=await asyncio.wait_for(self.presence_provider(row),18)
                except Exception:report={"state":"unknown","code":"NATIVE_PRESENCE_UNAVAILABLE"}
            if not self._running(lease):return
            old=self.presence.get(pair,{})
            if not isinstance(report,dict):report={"state":"unknown","code":"NATIVE_PRESENCE_INVALID"}
            state=report.get("state")
            observed=report.get("self_uid")
            if report.get("code")=="NATIVE_ACCOUNT_CHANGED":
                # Invalidate the old lease immediately, including before the second
                # observation. No queued command may execute using the new login.
                self.presence[pair]={"state":"offline","code":"NATIVE_ACCOUNT_CHANGED","checked_at":self.clock()}
                self.errors["presence:"+pair[1]]="NATIVE_ACCOUNT_CHANGED"
                candidate=(observed,self.clock())
                previous=self._identity_candidates.get(pair)
                self._identity_candidates[pair]=candidate
                if (row["channel"]=="qidian" and isinstance(observed,str) and observed.isascii() and observed.isdigit()
                        and 5<=len(observed)<=20 and observed!=pair[1]
                        and previous and previous[0]==observed and 0<self.clock()-previous[1]<=30):
                    old_host=self.hosts.get(pair)
                    if old_host is not None:
                        await old_host.stop()
                        if not self._running(lease) or self.hosts.get(pair) is not old_host:return
                        port=getattr(old_host,"port",None)
                        if ((port is not None and not port.quiescent())
                                or (self.bus is not None and not self.bus.account_quiescent(pair[0]))):
                            self.errors["presence:"+pair[1]]="NATIVE_OLD_TASK_FINISHING"
                            return
                        ledger=getattr(old_host,"ledger",None)
                        if ledger is not None:
                            ledger.activate_context(uuid.uuid4().hex,int(self.clock()*1000000))
                        self.hosts.pop(pair,None)
                    self.histories.pop(pair,None)
                    updated=self.store.observe_qidian_identity(pair[0],pair[1],observed)
                    if updated:
                        self._identity_candidates.pop(pair,None)
                        self.errors.pop("presence:"+pair[1],None)
                        new_pair=(pair[0],observed)
                        self.presence[new_pair]={"state":"online","code":"NATIVE_ACCOUNT_CHANGED","confirmed_at":self.clock(),"checked_at":self.clock()}
                        self.publisher.request_sync(observed,False)
                        if self.bus is not None:
                            self.bus.events.emit("account_updated",payload={"id":pair[0],"self_uid":observed,"reason":"native_account_changed"},account_id=pair[0],channel="qidian")
                        self._contacts_wake.set();self._history_wake.set()
                self._wake.set()
                return
            self._identity_candidates.pop(pair,None)
            if state=="online" and report.get("self_uid")!=pair[1]:state="unknown"
            if state=="online":self.presence[pair]={"state":"online","code":report.get("code"),"confirmed_at":self.clock(),"checked_at":self.clock()}
            elif state=="offline":self.presence[pair]={"state":"offline","code":report.get("code"),"checked_at":self.clock()}
            else:self.presence[pair]={**old,"code":report.get("code","NATIVE_PRESENCE_UNVERIFIED"),"checked_at":self.clock()}
            if self.online(*pair):self.errors.pop("presence:"+pair[1],None)
            else:self.errors["presence:"+pair[1]]=self.presence[pair].get("code","NATIVE_PRESENCE_UNVERIFIED")
        await asyncio.gather(*(probe(row) for row in self.rows()))
        self._wake.set()
    async def _native_presence_loop(self):
        while self.active:
            try:await self.probe_presence_once()
            except Exception as exc:self.errors["presence"]=type(exc).__name__
            await _wait_for_wake(self._presence_wake, 10)
            self._presence_wake.clear()
    async def _history_loop(self):
        while self.active:
            pairs=[p for p in self.histories if self.online(*p)]
            if pairs:
                pair=pairs[self._history_next % len(pairs)];self._history_next+=1
                try:
                    await asyncio.to_thread(self.histories[pair].tick)
                    self.errors.pop("history:"+pair[1],None)
                except Exception as exc:self.errors["history:"+pair[1]]=type(exc).__name__
            await _wait_for_wake(self._history_wake, 2)
            self._history_wake.clear()
    async def _contacts_loop(self):
        while self.active:
            self._contacts_wake.clear()
            try:await asyncio.to_thread(self.metadata_once)
            except Exception as exc:self.errors["metadata"]=type(exc).__name__
            await _wait_for_wake(self._contacts_wake, 10)
