"""V2 source intake and execution host using the shared authenticated OSS wire.
The old xj_command/xj_session dispatch and ingestion modules are not imported.
"""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import hashlib
import time
from relay.file_gateway import timing_event
from .prices import InvalidFact
from .application_store import TRANSPORT_RETIRED
from .store import CorrectionTargetPending, encoded, identity, new_id, reply_wire, rotating_page
def _reply_wire(value):
    """Qidian quote context from the wire; malformed shapes degrade to None, never quarantine."""
    return reply_wire(value)
class Inbox:
    def __init__(self,service,transport):
        self.service,self.transport=service,transport
        self._retries={}
    def apply(self,binding,envelope):
        started=time.monotonic()
        ref=hashlib.sha256(str(envelope.get('message_id','')).encode()).hexdigest()
        timing_event('business_ingest_started',message_ref=ref)
        code='RETURNED'
        try:
            return self._apply(binding,envelope)
        except Exception:
            code='REJECTED_OR_FAILED'
            raise
        finally:
            timing_event('business_ingest_completed',message_ref=ref,code=code,
                         elapsed_ms=round((time.monotonic()-started)*1000,3))

    def _apply_receipt_or_ack(self, binding, envelope, payload, kind, store, owner):
        table,key=('xj2_command','command_id') if kind=='receipt' else ('xj2_session_reset','reset_id')
        value=payload.get(key)
        with store.db.transaction(write=False) as tx:
            if not tx.execute('SELECT 1 FROM '+table+' WHERE '+key+'=?',(value,)).fetchone():return None
        if kind=='session_reset_ack':
            return self.service.session_reset.accept_ack(binding,payload)
        row=self.service.commands_core.get(owner,payload.get('command_id'))
        with store.db.transaction(write=False) as tx:thread=store._thread(tx,owner,row['thread_id'])
        if thread.get('workbench_id')!=binding.workbench_id or thread['account_uid']!=binding.account_uid:raise InvalidFact('Receipt belongs to another collector thread')
        for key,value in (('command_id',row['command_id']),('content_hash',row['content_hash']),('peer_id',thread['peer_uid']),('account_uid',thread['account_uid'])):
            if payload.get(key)!=value or envelope.get(key)!=value:raise InvalidFact('Receipt identity/content mismatch')
        status=str(payload.get('status','')).upper()
        if status in ('PENDING','ACCEPTED'):return None
        return self.service.commands_core.receipt(owner,row['command_id'],account_uid=thread['account_uid'],peer_uid=thread['peer_uid'],content_hash=row['content_hash'],status=status,evidence=payload.get('evidence'),native_id=payload.get('native_id'),occurred_at=payload.get('executed_at'))

    def _apply_native_echo(self, binding, envelope, payload, store, owner, peer, preferences, direction, occurred, native):
        source_command=payload.get('source_command_id')
        if direction!='out' or not source_command:
            return None
        row=self.service.commands_core.get(owner,source_command)
        with store.db.transaction(write=False) as tx:origin=store._thread(tx,owner,row['thread_id'])
        if origin.get('workbench_id')!=binding.workbench_id:raise InvalidFact('Native echo belongs to another collector thread')
        if json.loads(row['body_json'])['text']!=payload.get('text'):raise InvalidFact('Native echo differs from immutable command text')
        context=payload.get('context_id',envelope.get('context_id',preferences.get('context_id')))
        return self.service.commands_core.receipt(owner,source_command,account_uid=binding.account_uid,peer_uid=peer,content_hash=row['content_hash'],status='SENT',evidence='native:'+str(native),native_id=native,occurred_at=occurred,
            source_context={'workbench_id':binding.workbench_id,'context_id':context,
                            'created_at':envelope.get('created_at',0),
                            'historical':bool(payload.get('historical') or envelope.get('transport_replay'))})

    def _apply_event_ingest(self, binding, envelope, payload, store, owner, peer, preferences, direction, occurred, native):
        kind=payload.get('event_kind',payload.get('kind','message'))
        if kind=='private':kind='message'
        day=payload.get('trade_day')
        if not day and type(occurred) in (int,float):
            try:day=datetime.fromtimestamp(occurred,ZoneInfo('Asia/Shanghai')).date().isoformat()
            except (ValueError,OverflowError,OSError):raise InvalidFact('Invalid native trade date') from None
        reply=_reply_wire(payload.get('reply'))
        with store.write(owner) as tx:
            selected=store.require_binding(tx,owner)
            if any(selected[k]!=getattr(binding,k) for k in ('account_uid','workbench_id')):
                raise PermissionError('Collector/account binding changed during intake')
            if envelope.get('created_at',0)<json.loads(selected['config_json']).get('context_started_at',0):
                payload={**payload,'historical':True}
            thread=tx.execute('SELECT * FROM xj2_thread WHERE owner_id=? AND workbench_id=? AND account_uid=? AND peer_uid=?',(owner,binding.workbench_id,binding.account_uid,peer)).fetchone()
            if thread:tid=thread['thread_id']
            else:
                tid=new_id();tx.execute('INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision) VALUES(?,?,?,?,?,0,0)',(tid,owner,binding.workbench_id,binding.account_uid,peer))
                store._restore_thread_reset(tx,owner,binding.account_uid,peer,tid,binding.workbench_id)
        return store.ingest(owner,tid,event_id=payload.get('event_id'),source_seq=payload.get('source_seq'),text=payload.get('text'),
                 trade_day=day,occurred_at=occurred,direction=direction,historical=bool(payload.get('historical') or envelope.get('transport_replay')),
                 native_id=native,kind=kind,target_event_id=payload.get('target_event_id'),reply=reply,
                 # A native outbound message without a source command is chat history.
                 # A human takeover is an explicit workspace operation.
                 manual_fence_id=envelope.get('manual_fence_id') if direction=='in' else None,
                 manual_fence_version=envelope.get('manual_fence_version',0) if direction=='in' else 0,
                 manual_outbound=direction=='in', intake_binding={'account_uid':binding.account_uid,'workbench_id':binding.workbench_id},
                 intake_created_at=envelope.get('created_at',0))

    def _apply(self,binding,envelope):
        store=self.service.store;owner=binding.owner_user_id
        if getattr(binding,'channel','qidian')!='qidian' or envelope.get('channel','qidian')!='qidian':raise PermissionError('V2 negotiation only accepts Qidian accounts')
        if envelope.get('owner_user_id')!=owner:raise PermissionError('Wrong event owner')
        if any(envelope.get(k)!=getattr(binding,k) for k in ('account_uid','workbench_id')):
            raise PermissionError('Input envelope differs from authenticated collector/account')
        payload=envelope.get('payload')
        if not isinstance(payload,dict):raise InvalidFact('Invalid input envelope')
        kind=envelope.get('kind')
        current=store.binding_for(owner)
        selected=bool(current and all(current[k]==getattr(binding,k) for k in ('account_uid','workbench_id')))
        if not selected and kind!='receipt':
            raise PermissionError('Collector/account binding does not match V2 business state')
        if kind in ('receipt','session_reset_ack'):
            return self._apply_receipt_or_ack(binding, envelope, payload, kind, store, owner)
        if kind in ('contacts','catalog'):return None
        if kind!='event':raise InvalidFact('Unsupported business input envelope')
        peer=payload.get('peer_id')
        if peer!=envelope.get('peer_id'):raise InvalidFact('Counterparty envelope mismatch')
        identity(peer,'counterparty')
        session=payload.get('session')
        if session is not None and (not isinstance(session,dict) or session.get('kind') not in ('private','group')):
            raise InvalidFact('Invalid native session kind')
        # Native archive/capture keeps its own records. Group events must never
        # create a bilateral negotiation thread or trigger a manual-send fence.
        if (session is not None and session['kind']=='group') or peer.startswith('g_') or peer.endswith('@chatroom'):
            return None
        preferences=store.preferences(owner)
        if envelope.get('created_at',0)<preferences.get('context_started_at',0):
            payload={**payload,'historical':True}
        direction=payload.get('direction',payload.get('dir','in'))
        direction={'incoming':'in','inbound':'in','outgoing':'out','outbound':'out'}.get(direction,direction)
        occurred=payload.get('occurred_at',payload.get('ts'))
        if type(occurred) in (int,float) and occurred>100000000000:occurred/=1000
        native=payload.get('ext_msg_id') or payload.get('native_id') or payload.get('source_message_id')
        if direction=='out' and payload.get('source_command_id'):
            return self._apply_native_echo(binding, envelope, payload, store, owner, peer, preferences, direction, occurred, native)
        return self._apply_event_ingest(binding, envelope, payload, store, owner, peer, preferences, direction, occurred, native)
    def poll_once(self):
        if self.transport is None:return 0
        adapters=list({id(a):a for a in getattr(self.transport,'adapters',{}).values()}.values())
        done=0
        for adapter in adapters:
            if getattr(adapter.binding,'channel','qidian')!='qidian':continue
            owner=adapter.binding.owner_user_id
            try:
                if hasattr(adapter,'managed_claim') and not adapter.readiness_guard():continue
                items=adapter.poll(limit=50)
            except Exception as exc:
                self.service.diagnostics.record('inbox',owner=owner,code='TRANSPORT_POLL_FAILED',error=exc);continue
            for item in items:
                envelope=item.get('envelope') if isinstance(item,dict) else None
                token=item.get('source_token') if isinstance(item,dict) else None
                try:
                    self.apply(adapter.binding,envelope)
                    self._retries.pop(self._retry_key(owner,token),None)
                    self._release_waiting(adapter.binding,envelope)
                except CorrectionTargetPending as exc:
                    # The edit/retract is kept verbatim until its target event arrives.
                    payload=envelope.get('payload') if isinstance(envelope,dict) else {}
                    self.service.store.quarantine_inbound(owner,adapter.binding,envelope,token,reason='TARGET_PENDING',state='WAITING_TARGET',
                        target_event_id=payload.get('target_event_id') if isinstance(payload,dict) else None)
                    self.service.diagnostics.record('inbox',owner=owner,code='INBOUND_TARGET_PENDING',error=exc)
                except (ValueError,PermissionError) as exc:
                    self.service.store.quarantine_inbound(owner,adapter.binding,envelope,token,reason=type(exc).__name__+': '+str(exc))
                    self.service.diagnostics.record('inbox',owner=owner,code='INBOUND_QUARANTINED',error=exc)
                except Exception as exc:
                    key=self._retry_key(owner,token);self._retries[key]=self._retries.get(key,0)+1
                    if self._retries[key]<self.service.store.settings.inbound_retry_attempts:
                        self.service.diagnostics.record('inbox',owner=owner,code='BUSINESS_INGEST_RETRY',error=exc);continue
                    self._retries.pop(key,None)
                    self.service.store.quarantine_inbound(owner,adapter.binding,envelope,token,reason='RETRY_EXHAUSTED: '+type(exc).__name__)
                    self.service.diagnostics.record('inbox',owner=owner,code='INBOUND_QUARANTINED',error=exc)
                try:adapter.ack(token);done+=1
                except Exception as exc:self.service.diagnostics.record('inbox',owner=owner,code='CURSOR_ACK_RETRY',error=exc)
        return done
    @staticmethod
    def _retry_key(owner,token):
        try:return owner,encoded(token)
        except (TypeError,ValueError):return owner,ascii(token)
    def _release_waiting(self,binding,envelope):
        """Apply held edits/retracts whose target event has now been stored."""
        payload=envelope.get('payload') if isinstance(envelope,dict) else None
        if not isinstance(payload,dict) or not isinstance(payload.get('event_id'),str) or not isinstance(payload.get('peer_id'),str):return
        owner=binding.owner_user_id
        after=None
        while True:
            rows=self.service.store.quarantined(owner,state='WAITING_TARGET',peer_uid=payload['peer_id'],
                                                target_event_id=payload['event_id'],after=after)
            for held in rows:
                if (held['account_uid'],held['workbench_id'])!=(binding.account_uid,binding.workbench_id):continue
                try:self._replay_one(owner,held['quarantine_id'],binding=binding)
                except Exception as exc:
                    self.service.diagnostics.record('inbox',owner=owner,code='INBOUND_HELD_REPLAY_FAILED',error=exc,entity=held['quarantine_id'])
            if len(rows)<100:return
            after=rows[-1]['quarantine_id']

    def _replay_one(self,owner,qid,*,binding=None):
        store=self.service.store
        # Serialize replay and discard. A valid native manual fence must survive an invalid text body,
        # just as it does in ordinary intake; only a fully applied envelope can receive a final resolution.
        failure=None
        with store.db.atomic():
            with store.write(owner) as tx:
                held=store.quarantine_item(tx,owner,qid)
                if not held or held['state'] not in ('QUARANTINED','WAITING_TARGET'):
                    raise InvalidFact('QUARANTINE_NOT_REPLAYABLE')
                if binding is None:
                    wanted=(owner,held['workbench_id'],held['account_uid'])
                    binding=next((a.binding for a in getattr(self.transport,'adapters',{}).values()
                                  if (a.binding.owner_user_id,a.binding.workbench_id,a.binding.account_uid)==wanted),None)
                if binding is None:raise InvalidFact('QUARANTINE_SOURCE_COLLECTOR_UNAVAILABLE')
                try:
                    result=self.apply(binding,held['envelope'])
                except Exception as exc:
                    if not getattr(exc,'native_fence_committed',False):raise
                    failure=exc
                else:
                    if not store.resolve_quarantine(owner,qid,'REPLAYED'):raise InvalidFact('QUARANTINE_NOT_REPLAYABLE')
        if failure is not None:raise failure
        return binding,held['envelope'],result

    def replay(self,owner,quarantine_id):
        """Explicit human replay of one owned record, independent of list position."""
        binding,envelope,result=self._replay_one(owner,quarantine_id)
        self._release_waiting(binding,envelope)
        return {'quarantine_id':quarantine_id,'state':'REPLAYED','result':result}
class Dispatcher:
    def __init__(self,service,transport):
        self.service,self.store,self.commands=service,service.store,service.commands_core
        self.transport=transport
        self._last_check={}
        self._reconcile_cursor=''
        self._queued_cursor=''
    def _wire(self,owner,row):
        with self.store.write(owner) as tx:
            original=self.commands._command(tx,owner,row['command_id'])
            result=json.loads(original['result_json'])
            thread=self.store._thread(tx,owner,original['thread_id'])
            if not thread.get('workbench_id'):raise InvalidFact('Thread collector provenance is not established')
            if result.get('wire'):
                expected={'owner_user_id':owner,'workbench_id':thread['workbench_id'],'account_uid':thread['account_uid'],
                          'peer_id':thread['peer_uid'],'command_id':original['command_id'],'content_hash':original['content_hash'],
                          'account_epoch':original['account_epoch']}
                if any(result['wire'].get(k)!=v for k,v in expected.items()):raise InvalidFact('Stored command identity differs from its thread')
                return result['wire']
            if self.commands._retired(tx,owner,original):
                raise InvalidFact('RETIRED_COMMAND_FROZEN_WIRE_UNAVAILABLE')
            binding=self.store.require_binding(tx,owner)
            if binding['transport']!='oss':raise InvalidFact(TRANSPORT_RETIRED)
            self.store.require_current_thread(tx,owner,original['thread_id'])
            body=json.loads(original['body_json'])
            wire={'business_version':'2.2','command_id':original['command_id'],'owner_user_id':owner,
                  'account_uid':thread['account_uid'],'peer_id':thread['peer_uid'],'workbench_id':thread['workbench_id'],
                  'account_epoch':original['account_epoch'],
                  'kind':'manual_send' if body['kind']=='MANUAL' else 'send_text','op':'send_text','text':body['text'],
                  'content_hash':original['content_hash'],'control_version':result['dispatch_version'],
                  'expires_at':original['expires_at'],'transport':binding['transport'],
                  'source_watermark':result['source_watermark'],'dispatch_watermark':result['dispatch_watermark']}
            preferences=json.loads(tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()['config_json'])
            if preferences.get('context_id'):wire['context_id']=preferences['context_id']
            if thread['receiver_fence_id']:
                wire.update(receiver_fence_id=thread['receiver_fence_id'],receiver_fence_version=thread['receiver_fence_version'])
            result['wire']=wire
            tx.execute('UPDATE xj2_command SET result_json=? WHERE command_id=?',(encoded(result),original['command_id']))
            return wire
    def _result(self,owner,wire,result):
        if not isinstance(result,dict) or any(result.get(k)!=wire[k] for k in ('command_id','account_uid','peer_id','content_hash')):
            raise InvalidFact('Transport result does not match command')
        state=result.get('status')
        if state in ('accepted','pending'):return
        self.commands.receipt(owner,wire['command_id'],account_uid=wire['account_uid'],peer_uid=wire['peer_id'],content_hash=wire['content_hash'],status=str(state).upper(),evidence=result.get('evidence'),native_id=result.get('native_id'),occurred_at=result.get('executed_at'))
    def _uncertain(self,owner,wire,exc):
        self.commands.receipt(owner,wire['command_id'],account_uid=wire['account_uid'],peer_uid=wire['peer_id'],content_hash=wire['content_hash'],status='UNKNOWN',evidence='transport-uncertain:'+type(exc).__name__)
        self.service.diagnostics.record('dispatch',owner=owner,code='DELIVERY_UNCERTAIN',error=exc,entity=wire['command_id'])
    def _collector_checks_watermark(self,wire):
        # Only the selected account's advertised execution capability authorizes dispatch.
        adapter=self.transport.adapters.get((wire['owner_user_id'],wire['account_uid'],wire['transport']))
        if adapter is None:return False
        catalog=adapter.catalog()
        return (catalog.get('account_uid')==wire['account_uid'] and
                'negotiation-v22-watermark' in catalog.get('capabilities',[]))
    def _reconcile_unavailable(self,owner,cid,code):
        with self.store.write(owner) as tx:
            self.commands._command(tx,owner,cid)
            if self.commands._reconcile_diagnostic(tx,owner,cid)!=code:
                self.store.audit(tx,owner,'command_reconcile_unavailable',cid,{'code':code})
    def run_once(self):
        processed=0
        # Expiry is local bookkeeping, independent of whether sending is enabled.
        # Never claim a fresh command or alter a submitted/uncertain command here.
        with self.store.db.transaction(write=False) as tx:
            expired=tx.execute("SELECT c.command_id,g.owner_id FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id WHERE c.state='QUEUED' AND c.expires_at<=? ORDER BY c.expires_at,c.command_id LIMIT 20",(self.store.clock(),)).fetchall()
        for row in expired:
            with self.store.write(row['owner_id']) as tx:
                current=self.commands._command(tx,row['owner_id'],row['command_id'])
                if current['state']=='QUEUED' and current['expires_at']<=self.store.clock():
                    self.commands._cancel_unsubmitted(tx,current,'EXPIRED_BEFORE_DISPATCH')
                    processed+=1
        # A submitted command without any native result cannot stay PENDING forever.
        with self.store.db.transaction(write=False) as tx:
            stale=tx.execute("SELECT c.command_id,g.owner_id FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id WHERE c.state='PENDING' AND c.expires_at<=? ORDER BY c.expires_at,c.command_id LIMIT 20",
                             (self.store.clock()-self.store.settings.pending_grace_seconds,)).fetchall()
        for row in stale:
            try:
                if self.commands.expire_pending(row['owner_id'],row['command_id'])=='UNKNOWN':processed+=1
            except Exception as exc:
                self.service.diagnostics.record('dispatch',owner=row['owner_id'],code='PENDING_TIMEOUT_RETRY',error=exc,entity=row['command_id'])
        if self.transport is None:return processed
        with self.store.db.transaction(write=False) as tx:
            # Rotate a bounded scan before selecting the due execution batch.
            base="SELECT c.*,g.owner_id FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id WHERE c.state IN ('PENDING','UNKNOWN') "
            pending = rotating_page(tx, base, 'c.command_id', self._reconcile_cursor, self.store.settings.page_size)
        checked=0
        for row in pending:
            owner=row['owner_id'];cid=row['command_id']
            self._reconcile_cursor=cid
            # Only an original receipt or explicit human reconciliation may close
            # a command claimed before an institutional wire-key rollover.
            if json.loads(row['result_json']).get('wire_renewal_review'):continue
            if self._last_check.get(cid,0)>self.store.clock():continue
            self._last_check[cid]=self.store.clock()+self.store.settings.retry_seconds
            try:wire=self._wire(owner,row)
            except (InvalidFact,PermissionError,KeyError) as exc:
                self._reconcile_unavailable(owner,cid,str(exc));continue
            adapters=getattr(self.transport,'adapters',None)
            if adapters is not None:
                adapter=adapters.get((owner,wire['account_uid'],wire['transport'])) or adapters.get(wire['transport'])
                binding=getattr(adapter,'binding',None)
                if not binding or any(getattr(binding,k,None)!=wire.get(k) for k in ('owner_user_id','account_uid','workbench_id')):
                    self._reconcile_unavailable(owner,cid,'ORIGINAL_COLLECTOR_UNAVAILABLE');continue
                if wire.get('context_id')!=getattr(adapter,'context_id',None):
                    self._reconcile_unavailable(owner,cid,'ORIGINAL_CONTEXT_UNAVAILABLE');continue
            with self.store.write(owner) as tx:
                current=self.commands._command(tx,owner,cid)
                if current['state'] not in ('PENDING','UNKNOWN'):continue
                retired=self.commands._retired(tx,owner,current)
                body=json.loads(current['body_json'])
                reason='WORKSPACE_RETIRED' if retired else self.commands._scope_gate(tx,owner,current['member_id'],json.loads(current['basis_json']),body,command_id=cid)
                cancel=bool(current['cancel_requested'] or reason or current['expires_at']<=self.store.clock())
            # Retired commands are queried by frozen ID, never resubmitted.
            try:
                self._result(owner,wire,self.transport.reconcile(wire) if retired else self.transport.cancel(wire) if cancel else self.transport.reconcile(wire))
                self._reconcile_unavailable(owner,cid,None)
            except Exception as exc:
                if retired:self._reconcile_unavailable(owner,cid,'ORIGINAL_QUERY_FAILED:'+type(exc).__name__)
                else:self._uncertain(owner,wire,exc)
            processed+=1
            checked+=1
            if checked==20:break
        now=self.store.clock()
        self._last_check={cid:due for cid,due in self._last_check.items() if due>now}
        with self.store.db.transaction(write=False) as tx:
            base="SELECT c.command_id,g.owner_id,t.account_uid FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id JOIN xj2_thread t ON t.thread_id=c.thread_id JOIN xj2_binding b ON b.owner_id=t.owner_id AND b.account_uid=t.account_uid AND b.workbench_id=t.workbench_id AND b.transport='oss' WHERE c.state='QUEUED' "
            queued = rotating_page(tx, base, 'c.command_id', self._queued_cursor, self.store.settings.page_size)
        submitted=0
        for row in queued:
            if submitted==20:break
            owner=row['owner_id'];cid=row['command_id']
            self._queued_cursor=cid
            adapter=getattr(self.transport,'adapters',{}).get((owner,row['account_uid'],'oss'))
            if getattr(adapter,'transport_renewal_pending',False):
                continue
            if getattr(adapter,'managed_claim',False) and (not adapter.context_ready or not adapter.readiness_guard()):
                continue
            claim=self.commands.claim(owner,cid)
            if claim is None:continue
            submitted+=1
            try:wire=self._wire(owner,claim)
            except (InvalidFact,PermissionError,KeyError) as exc:
                self._reconcile_unavailable(owner,cid,str(exc));continue
            try:
                if not self._collector_checks_watermark(wire):
                    self.commands.receipt(owner,cid,account_uid=wire['account_uid'],peer_uid=wire['peer_id'],content_hash=wire['content_hash'],status='FAILED',evidence='collector-v22-capability-not-confirmed-before-submit')
                    continue
                result=self.transport.send(wire) if self.commands.execution_permission(owner,cid) else self.transport.cancel(wire)
                self._result(owner,wire,result)
            except Exception as exc:self._uncertain(owner,wire,exc)
            processed+=1
        return processed
