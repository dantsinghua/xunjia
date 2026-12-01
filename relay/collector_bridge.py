"""Injectable collector loop; does not start accounts, pollers or network clients.

Disable the legacy xunjia poller before installing this bridge. The file carrier shares the receiver ledger and source publication
state. Run run_once() in the collector's existing scheduler, not a second agent.
"""
from __future__ import annotations

import math

from relay.protocol import (
    Codec, EnvelopeNotReady, EnvelopeRejected, ProtocolError, digest, result, token, validate_command,
)
from server.receiver_ledger import ReceiverLedger
from server.transports import TransportUnavailable
from server.file_gateway_transport import (
    FileGatewayTransport, publication_network_error, CollectorNotReady, require_collector_ready,
)

DOWNLINK_ORDER = {'session_reset': -1, 'cancel': 0, 'query': 1, 'command': 2}


class CollectorBridge:
    def __init__(self, *, ledger: ReceiverLedger, adapters: dict, native_send,
                 native_reconcile, primary_transport: str | None = None, object_store=None,
                 echo_wait_seconds=5, native_verification_budget=5, native_quiescent=None):
        if object_store is not None:
            raise TransportUnavailable('DIRECT_OSS_RETIRED_USE_FILE_GATEWAY')
        if not (0 < echo_wait_seconds <= 5 and echo_wait_seconds <= native_verification_budget):
            raise ValueError('echo等待须为正数且不超过5秒及native验证预算')
        self.echo_wait_seconds=echo_wait_seconds
        if primary_transport is not None and (primary_transport not in adapters or primary_transport not in ('oss',)):
            raise TransportUnavailable('NOT_CONFIGURED: COLLECTOR_PRIMARY_TRANSPORT')
        self.ledger, self.binding, self.adapters = ledger, ledger.binding, adapters
        self.native_send, self.native_reconcile = native_send, native_reconcile
        self.native_quiescent = native_quiescent
        self.readiness_guard = None
        # The construction hint is accepted for existing schedulers only. Native
        # events always use every configured uplink; command.transport selects replies.
        self.last_publication_errors = []
        self.last_poll_at = None
        self.codec = Codec(self.binding, clock=ledger.clock)
        for route,adapter in adapters.items():
            if route not in ('oss',) or adapter.binding != self.binding:
                raise ProtocolError('采集桥通道与固定绑定不匹配')
            if route == 'oss' and not getattr(adapter,'polls_downlink',False):
                raise TransportUnavailable('DIRECT_OSS_RETIRED_USE_FILE_GATEWAY')
        paths={adapter.store.path.resolve() for adapter in adapters.values()}
        if not adapters or len(paths)!=1:raise ProtocolError('采集上行必须使用同一持久事件账本')
        adapter = adapters.get('oss')
        if isinstance(adapter, FileGatewayTransport) and adapter.role == 'collector':
            ledger.control_gate = adapter.store.execution_gate

    def _require_ready(self):
        require_collector_ready(self.readiness_guard)

    def _oss_inputs(self, limit, errors):
        if 'oss' not in self.adapters:return []
        adapter=self.adapters['oss']
        if getattr(adapter,'polls_downlink',False):
            if getattr(adapter,'role',None)!='collector':
                errors.append('FILE_GATEWAY_COLLECTOR_ROLE_REQUIRED');return []
            try:
                self._require_ready()
                rows=(adapter.poll(limit=limit,control_intake=True) if isinstance(adapter,FileGatewayTransport)
                      else adapter.poll(limit=limit))
                self._require_ready()
            except CollectorNotReady:
                raise
            except EnvelopeNotReady:
                errors.append('ENVELOPE_TIME_AHEAD');return []
            except Exception:
                errors.append('FILE_GATEWAY_DOWNLINK_UNAVAILABLE');return []
            self.last_poll_at=self.ledger.clock()
            if getattr(adapter, 'background_errors', None):
                errors.append('FILE_GATEWAY_BACKGROUND_PENDING')
            return [(row['envelope'],'file-gateway:'+row['source_token'],digest(row['envelope']),adapter,row['source_token']) for row in rows]
        raise TransportUnavailable('DIRECT_OSS_RETIRED_USE_FILE_GATEWAY')

    def receive_only(self, limit=50):
        """Intake while the host cannot establish its native safety barriers."""
        received=0;errors=[]
        for adapter in self.adapters.values():
            receive=getattr(adapter,'receive_only',None)
            if not callable(receive):
                errors.append('RECEIVE_ONLY_UNAVAILABLE')
                continue
            try:
                received+=receive(limit=limit)
                self.last_poll_at=self.ledger.clock()
            except Exception:errors.append('FILE_GATEWAY_DOWNLINK_UNAVAILABLE')
        return {'processed':0,'received':received,'errors':errors,'receive_only':True}

    def run_once(self, limit=50):
        if not 1<=limit<=200:raise ValueError('采集批量须为1至200')
        try:
            self._require_ready()
        except CollectorNotReady:
            result = self.receive_only(limit=limit)
            result['errors'].append('NATIVE_INTAKE_NOT_READY')
            return result
        progress = {'processed': 0, 'errors': []}
        try:
            return self._run_ready(limit, progress)
        except CollectorNotReady:
            progress['receive_only'] = True
            progress['errors'].append('NATIVE_INTAKE_NOT_READY')
            return progress

    def _ready(self, call, *args, **kwargs):
        """Every durable step re-checks native readiness immediately before it runs."""
        self._require_ready()
        return call(*args, **kwargs)

    def _run_ready(self, limit, progress):
        errors=progress['errors']
        degraded=self._settle_pending(limit, errors)
        if degraded is not None:
            return degraded
        inputs=self._oss_inputs(limit,errors)
        for item in sorted(inputs,key=lambda item:DOWNLINK_ORDER.get(item[0].get('kind'),3)):
            env,source,fingerprint,adapter,source_token=item
            ack=(lambda:adapter.ack(source_token)) if adapter else (lambda:None)
            try:
                if self._handle_input(env,source,fingerprint,ack,errors):
                    progress['processed']+=1
            except CollectorNotReady:
                raise
            except EnvelopeNotReady:
                # Authenticated but ahead of the local clock: keep the source for a later tick.
                errors.append('ENVELOPE_TIME_AHEAD')
            except ProtocolError:
                self._reject_input(env,source,fingerprint,ack,errors)
            except Exception:
                errors.append('COMMAND_OR_RECEIPT_PERSISTENCE_UNAVAILABLE')
        self._flush_uplinks(limit, errors)
        return {'processed':progress['processed'],'errors':errors}

    def _settle_pending(self, limit, errors):
        try:self.flush_deferred()
        except CollectorNotReady:
            raise
        except Exception as exc:
            errors.append('DEFERRED_EVENT_PUBLICATION_PENDING')
            if not publication_network_error(exc):
                result = self.receive_only(limit=limit)
                result['errors'] = errors + result['errors']
                return result
        self._require_ready()
        try:self.progress_session_resets()
        except CollectorNotReady:
            raise
        except Exception:
            result = self.receive_only(limit=limit)
            result['errors'] = errors + ['SESSION_RESET_PROGRESS_PENDING'] + result['errors']
            return result
        return None

    def _handle_input(self, env, source, fingerprint, ack, errors):
        """Return True when the input was fully settled and acknowledged."""
        if self._ready(self.ledger.source_done,source,fingerprint):
            self._ready(ack)
            return False
        # File intake authenticated the envelope; revalidate current identity
        # immediately before entering the execution ledger. Expired command,
        # query and cancel inputs still enter the ledger: it settles them from
        # durable evidence (never executing an expired command) so the service
        # receives a terminal receipt instead of silence.
        kind=env.get('kind')
        self.codec._validate(env, allow_expired=kind in ('command','query','cancel'))
        command=env['payload']
        if kind not in DOWNLINK_ORDER:
            self._ready(self.ledger.mark_source,source,fingerprint,reason='unsupported-downlink-kind')
            self._ready(ack)
            errors.append('UNSUPPORTED_DOWNLINK_KIND')
            return False
        reply=self.adapters.get(command.get('transport'))
        if reply is None:
            raise EnvelopeRejected('COMMAND_REPLY_TRANSPORT_UNAVAILABLE')
        if kind=='session_reset':
            state=self._ready(self.ledger.session_reset,command,native_quiescent=self.native_quiescent,
                published_source_highwater=reply.store.source_highwater)
            self._ready(reply.queue_session_reset_ack,state)
            self._ready(self.ledger.mark_source,source,fingerprint,reason='session-reset-ack-queued')
            self._ready(ack)
            return True
        if kind=='cancel':
            outcome=self._ready(self.ledger.cancel,command)
            if outcome.get('status')=='unknown':
                # Expiry cannot undo a native send. Read exact late
                # execution evidence; never re-execute the command.
                outcome=self._ready(self.ledger.reconcile,command,self.native_reconcile)
        elif kind=='query':
            outcome=self._ready(self.ledger.reconcile,command,self.native_reconcile)
        else:
            outcome=self._ready(self.ledger.execute,command,self.native_send)
        self._ready(self.flush_deferred)
        # A held command has never entered native execution. Keep the
        # original source unacked so clearing an echo hold can retry it.
        if outcome.get('evidence') in ('native-echo-classification-held','local-control-awaiting-application'):
            return False
        # Persist the outcome and receipt queue before acknowledging input.
        # Network failure later does not require repeating the native action.
        self._ready(reply.queue_receipt,command,outcome)
        self._ready(self.ledger.mark_source,source,fingerprint)
        self._ready(ack)
        return True

    def _reject_input(self, env, source, fingerprint, ack, errors):
        try:
            self._ready(self._reject_unroutable,env)
        except CollectorNotReady:
            raise
        except Exception:
            # Keep the input until its failure receipt is durable.
            errors.append('COMMAND_OR_RECEIPT_PERSISTENCE_UNAVAILABLE')
            return
        self._ready(self.ledger.mark_source,source,fingerprint,reason='command-validation-rejected')
        self._ready(ack)
        errors.append('COMMAND_VALIDATION_REJECTED')

    def _reject_unroutable(self, env):
        """A command naming a retired reply route was never executed: report it failed on the live route."""
        command=env.get('payload') if isinstance(env,dict) else None
        if env.get('kind')!='command' or not isinstance(command,dict) or command.get('transport') in self.adapters:
            return
        route=next(iter(self.adapters))
        routed={**command,'transport':route}
        try:
            validate_command(routed,self.binding)
            if any(env.get(key)!=routed.get(key) for key in ('command_id','peer_id','content_hash','control_version')):
                return
        except ProtocolError:
            return
        self.adapters[route].queue_receipt(routed,result(routed,'failed','collector-reply-transport-unavailable'))

    def _flush_uplinks(self, limit, errors):
        for adapter in self.adapters.values():
            self._require_ready()
            try:adapter.flush_publications(limit=limit)
            except CollectorNotReady:
                raise
            except Exception:errors.append('RECEIPT_PUBLICATION_PENDING')
        for route,adapter in self.adapters.items():
            self._require_ready()
            try:adapter.flush_events(limit=limit)
            except CollectorNotReady:
                raise
            except Exception:errors.append(route+':EVENT_PUBLICATION_PENDING')

    def progress_session_resets(self):
        """Resume a durable barrier after restart without re-executing a command."""
        acknowledgements=[]
        for request in self.ledger.pending_session_resets():
            self._require_ready()
            adapter=self.adapters.get(request['transport'])
            if adapter is None:
                raise TransportUnavailable('NOT_CONFIGURED: ORIGINAL_REPLY_TRANSPORT')
            ack=self.ledger.session_reset(request,native_quiescent=self.native_quiescent,
                published_source_highwater=adapter.store.source_highwater)
            self._require_ready()
            adapter.queue_session_reset_ack(ack)
            acknowledgements.append(ack)
        return acknowledgements

    def publish_capabilities(self,*,updated_at=None):
        capabilities=['negotiation-v22-watermark']
        if callable(self.native_quiescent) and callable(getattr(self.ledger,'session_reset',None)):
            capabilities.append('negotiation-v22-session-reset')
        payload={'account_uid':self.binding.account_uid,'workbench_id':self.binding.workbench_id,
                 'updated_at':self.ledger.clock() if updated_at is None else updated_at,
                 'capabilities':capabilities,'accounts':[{'account_uid':self.binding.account_uid}]}
        return [adapter.publish_catalog(payload) for adapter in self.adapters.values()]
    def replay_events(self,first_seq,last_seq):
        """Bounded administrator recovery; immutable native facts, read-only replay.

        Call only after inspecting the subscriber gap. This is not an HTTP route
        and never executes native_send or renews a send command's authorization.
        """
        adapter=next(iter(self.adapters.values()))
        sequences=adapter.queue_replay(first_seq,last_seq,routes=tuple(self.adapters))
        errors=[]
        for route,channel in self.adapters.items():
            try:channel.flush_events(limit=200)
            except Exception:errors.append(route+':EVENT_REPLAY_PENDING')
        return {'source_sequences':sequences,'state':'queued','errors':errors}

    def publish_native(self, event: dict, *, historical=False):
        """Publish one real native record. Never infer command ownership from text."""
        if not isinstance(event,dict) or type(historical) is not bool:
            raise ProtocolError('原生事件格式无效')
        data=dict(event)
        # Native facts cannot supply control authorization; only the durable
        # receiver ledger assigns these authenticated top-level metadata fields.
        data.pop('manual_fence_id',None);data.pop('manual_fence_version',None)
        occurred=data.get('occurred_at')
        if type(occurred) not in (int,float) or not math.isfinite(occurred):
            raise ProtocolError('原生事件必须提供真实秒级occurred_at')
        direction=data.get('direction',data.get('dir'))
        direction={'incoming':'in','inbound':'in','outgoing':'out','outbound':'out'}.get(direction,direction)
        if direction not in ('in','out'):raise ProtocolError('原生事件方向无效')
        peer=token(data.get('peer_id'))
        native_id=data.get('ext_msg_id') or data.get('source_message_id')
        if not isinstance(native_id,str) or not native_id:
            raise ProtocolError('原生事件缺少稳定消息ID')
        if not data.get('event_id'):
            data['event_id']='native-'+digest([self.binding.account_uid,peer,direction,native_id])
        data['direction']=direction;data['historical']=historical or data.get('historical') is True
        if direction=='in' and not data['historical']:
            self.ledger.begin_inbound(data['event_id'],peer)
        data.pop('source_command_id',None)
        if direction=='out':
            command_id=self.ledger.command_for_native(native_id,peer)
            if command_id:data['source_command_id']=command_id
            state=self.ledger.stage_out(data,self.echo_wait_seconds)
            if state=='waiting':return None
            return self.flush_deferred().get(data['event_id'])
        return self._publish_event(data)

    def flush_deferred(self):
        """Resolve exact evidence or fail closed; persist publication before release."""
        published={}
        for data in self.ledger.deferred_ready():
            published[data['event_id']]=self._publish_event(data)
            self.ledger.deferred_published(data['event_id'])
        return published

    def _publish_event(self,data):
        errors=[];sequence=None
        # Persist all route intents first. A failed OSS call cannot prevent SMTP
        # publication or erase its independent retry state (and vice versa).
        for route,adapter in self.adapters.items():
            try:
                sequence=adapter.queue_event(data,routes=tuple(self.adapters),control=self.ledger.event_control(data['event_id']))
                break
            except Exception:errors.append(route+':EVENT_JOURNAL_UNAVAILABLE')
        if sequence is None:
            self.last_publication_errors=errors
            raise TransportUnavailable('EVENT_JOURNAL_UNAVAILABLE')
        if data.get('direction')=='in' and not data.get('historical'):
            self.ledger.finish_inbound_journal(data['event_id'],data['peer_id'],sequence)
        for route,adapter in self.adapters.items():
            try:adapter.flush_events(limit=200)
            except Exception as exc:
                errors.append(route+':EVENT_PUBLICATION_PENDING')
                if not publication_network_error(exc):
                    self.last_publication_errors = errors
                    raise
        self.last_publication_errors=errors
        return sequence
