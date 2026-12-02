"""Reply transaction and durable command outcomes, isolated from peer facts.
No network I/O is performed here. The host MUST check execution_permission
immediately before native dispatch and carry dispatch_watermark to its receiver.
This module does not replace the Chatflow semantic/text validator.
"""
from __future__ import annotations
import json
import math
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from .prices import InvalidFact, Price, StaleDecision
from .reply_render import handoff_notice_source, validate_handoff_notice_text
from .store import RESET_TERMINAL, record_audit, _required_row, json_digest, encoded, identity, new_id, verified_native_send

class _PhysicalOwnerChanged(Exception):
    pass

class Commands:
    def __init__(self, store, *, current_day=None):
        self.store = store
        self.current_day = current_day
    @contextmanager
    def _physical_write(self, owner, command_id):
        """Discover, lock owners in one order, then recheck account handover."""
        for _ in range(3):
            with self.store.db.transaction(write=False) as tx:
                row = self._command(tx, owner, command_id)
                thread = self.store._thread(tx, owner, row['thread_id'])
                selected = tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?',
                                      (thread['account_uid'],)).fetchone()
            related = {selected['owner_id']} if selected else set()
            try:
                with self.store.write_related(owner, related) as tx:
                    current = tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?' +
                                         (' FOR UPDATE' if tx.mysql else ''), (thread['account_uid'],)).fetchone()
                    if current and current['owner_id'] not in related | {owner}:
                        raise _PhysicalOwnerChanged()
                    # No business row was locked or changed before all owners.
                    yield tx, current['owner_id'] if current else owner
                    return
            except _PhysicalOwnerChanged:
                continue  # The entire transaction rolled back; never add a late owner lock.
        raise InvalidFact('Account binding changed; retry the operation')

    def _pause_physical_peer(self, tx, owner, current_owner, row, reason, *, skip_original=False):
        thread = self.store._thread(tx, owner, row['thread_id'])
        peers = tx.execute('SELECT p.member_id,p.group_id,t.owner_id FROM xj2_peer p '
            'JOIN xj2_thread t ON t.thread_id=p.thread_id WHERE t.owner_id IN (?,?) '
            'AND t.account_uid=? AND t.peer_uid=?',
            (owner,current_owner,thread['account_uid'],thread['peer_uid'])).fetchall()
        affected = set()
        for peer in peers:
            if skip_original and peer['group_id']==row['group_id']:continue
            code = reason if peer['owner_id']==owner else 'PHYSICAL_DELIVERY_REVIEW_REQUIRED'
            tx.execute('UPDATE xj2_peer SET send_allowed=0,control_version=control_version+1 WHERE member_id=?',
                       (peer['member_id'],))
            self.store._cancel_commands(tx,member_id=peer['member_id'],reason=code)
            if peer['owner_id'] != owner:
                # This owner's diagnostic contains no other owner's identity,
                # command ID, message, price or original delivery evidence.
                record_audit(tx, new_id(), peer['owner_id'], 'physical_delivery_pause', peer['member_id'], self.store.clock(),
                             {'code':code})
                affected.add(peer['owner_id'])
        for who in sorted(affected):
            tx.execute('UPDATE xj2_owner SET projection_version=projection_version+1 WHERE owner_id=?',(who,))
    def _authorization_rows(self, tx, owner, member_id):
        member = self.store._member(tx, owner, member_id)
        group = self.store._group(tx, owner, member["group_id"])
        thread = self.store._thread(tx, owner, member["thread_id"])
        control = tx.execute("SELECT control_version,send_allowed FROM xj2_owner WHERE owner_id=?", (owner,)).fetchone()
        return member, group, thread, control

    def _basis(self, tx, owner, member_id, depends):
        return self._basis_from_rows(tx, owner, member_id, depends, self._authorization_rows(tx, owner, member_id))

    @staticmethod
    def _basis_from_rows(tx, owner, member_id, depends, rows):
        member, group, thread, control = rows
        binding=tx.execute('SELECT version FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        return {"binding_version":binding['version'] if binding else 0,
                "member_id": member_id, "member_version": member["version"],
                "member_control": member["control_version"], "group_id": group["group_id"],
                "group_policy": group["policy_version"], "group_control": group["control_version"],
                "group_volume_version": group["version"] if depends else None,
                "owner_control": control["control_version"], "trade_day": group["trade_day"],
                "observed_watermark": thread["analyzed_revision"]}
    def _command(self, tx, owner, command_id):
        sql = "SELECT c.* FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id WHERE c.command_id=? AND g.owner_id=?"
        return _required_row(tx, sql, (command_id, owner), "Unknown command for this owner")
    def get(self, owner, command_id):
        with self.store.db.transaction(write=False) as tx:
            return self._command(tx, owner, command_id)
    def _retired(self, tx, owner, row):
        thread=self.store._thread(tx,owner,row['thread_id'])
        return (self.store.group_is_retired(tx,owner,row['group_id'])
                or not self.store.thread_is_current(tx,thread)
                or row['account_epoch']!=self.store.thread_epoch(tx,thread,applied_only=True))
    def _review_context(self, tx, owner, row):
        thread = self.store._thread(tx, owner, row['thread_id'])
        binding = tx.execute('SELECT version,config_json,account_uid,workbench_id FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        control = tx.execute('SELECT control_version FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()
        group=self.store._group(tx,owner,row['group_id'])
        return {'owner_id':owner,'command_id':row['command_id'],'account_uid':thread['account_uid'],
                'workbench_id':thread['workbench_id'],'peer_id':thread['peer_uid'],
                'account_epoch':row['account_epoch'],'content_hash':row['content_hash'],
                'binding_version':binding['version'] if binding else None,
                'context_id':json.loads(binding['config_json']).get('context_id') if binding else None,
                'original_context_id':json.loads(row['result_json']).get('wire',{}).get('context_id'),
                'owner_control':control['control_version'],'dispatch_version':thread['dispatch_version'],
                'group_control':group['control_version'],'group_policy':group['policy_version'],
                'receiver_fence_id':thread['receiver_fence_id'],'receiver_fence_version':thread['receiver_fence_version'],
                'member_control':self.store._member(tx,owner,row['member_id'])['control_version'],
                'retired':self._retired(tx,owner,row), 'state':row['state']}
    def _review_hash(self, tx, owner, row):
        return json_digest({'result':json.loads(row['result_json']),
            'context':self._review_context(tx,owner,row)})
    @staticmethod
    def _reconcile_diagnostic(tx, owner, command_id):
        row=tx.execute("SELECT data_json FROM xj2_audit WHERE owner_id=? AND entity_id=? AND kind='command_reconcile_unavailable' ORDER BY created_at DESC,audit_id DESC LIMIT 1",(owner,command_id)).fetchone()
        return json.loads(row['data_json'])['code'] if row else None
    def _review_row(self, tx, owner, row):
        return {**row, 'review_context': self._review_context(tx, owner, row),
                'reconcile_status': self._reconcile_diagnostic(tx, owner, row['command_id']),
                'expected_result_hash': self._review_hash(tx, owner, row)}

    def review(self, owner, command_id):
        with self.store.db.transaction(write=False) as tx:
            return self._review_row(tx, owner, self._command(tx, owner, command_id))

    def unresolved(self, owner):
        with self.store.db.transaction(write=False) as tx:
            rows=tx.execute("SELECT c.* FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id WHERE g.owner_id=? AND c.state IN ('PENDING','UNKNOWN') ORDER BY c.created_at,c.command_id",(owner,)).fetchall()
            return [self._review_row(tx, owner, dict(row)) for row in rows]
    def adjudicate(self, owner, command_id, *, confirmed, expected_result_hash, status, evidence, native_id=None):
        """Human resolution is a fenced decision, not another native receipt."""
        if confirmed is not True or status not in ('SENT','FAILED','CANCELLED'):
            raise InvalidFact('Explicit terminal delivery adjudication required')
        identity(evidence,'adjudication evidence',2000)
        if status=='SENT':identity(native_id,'native message id')
        with self._physical_write(owner, command_id) as (tx, current_owner):
            row=self._command(tx,owner,command_id)
            if (row['state']!='UNKNOWN' and not (row['state']=='PENDING' and self._retired(tx,owner,row))
                    or expected_result_hash!=self._review_hash(tx,owner,row)):
                raise InvalidFact('请刷新原始执行证据、账号和控制版本后明确确认')
            context=self._review_context(tx,owner,row)
            result=json.loads(row['result_json'])
            # Preserve legacy projected evidence before future receipts rotate
            # it out of the bounded result window.
            for old in result.get('receipts',[]):
                receipt_id=json_digest([owner,command_id,old])
                if not tx.execute('SELECT 1 FROM xj2_audit WHERE audit_id=?',(receipt_id,)).fetchone():
                    record_audit(tx, receipt_id, owner, 'native_receipt', command_id, self.store.clock(),
                                 old)
            decision={'status':status,'evidence':evidence,'native_id':native_id,'owner_id':owner,
                      'expected_result_hash':expected_result_hash,'context':context,'created_at':self.store.clock(),'active':True}
            if result.get('adjudication'):
                result.setdefault('adjudication_history',[]).append(result['adjudication'])
            result['adjudication']=decision
            tx.execute('UPDATE xj2_command SET state=?,cancel_requested=1,result_json=? WHERE command_id=?',
                       (status,encoded(result),command_id))
            # Resolve this delivery only. The original facts/conflicts remain;
            # restarting automation requires a separate explicit user action.
            self._pause_physical_peer(tx,owner,current_owner,row,'HUMAN_DELIVERY_ADJUDICATION')
            tx.execute('UPDATE xj2_peer SET pending_command_id=NULL WHERE pending_command_id=?',(command_id,))
            record_audit(tx, new_id(), owner, 'command_adjudicated', command_id, self.store.clock(),
                         decision)
            return status
    def _reconfirmation_waiting(self,tx,owner,member,group,thread):
        """A current native SENT question is waiting for facts, not yet confirmed."""
        day=group['trade_day']
        if (member.get('reconfirm_day')!=day or not member.get('reconfirm_command_id')
                or group.get('owner_id')!=owner or thread.get('owner_id')!=owner
                or self.current_day is not None and day!=self.current_day()):return None
        sent=tx.execute("SELECT * FROM xj2_command WHERE command_id=? AND member_id=? AND group_id=? AND thread_id=? AND state='SENT'",
            (member['reconfirm_command_id'],member['member_id'],group['group_id'],thread['thread_id'])).fetchone()
        if not sent or not sent['native_id']:return None
        sent=dict(sent)
        source=tx.execute("""SELECT m.* FROM xj2_message m
            JOIN xj2_command_member cm ON cm.command_id=? AND cm.member_id=?
            JOIN xj2_scope s ON s.message_id=m.message_id AND s.member_id=cm.member_id AND s.relation='MENTION'
            WHERE m.thread_id=? AND m.native_id=? AND m.direction='out' AND m.kind='message' AND m.historical=0""",
            (sent['command_id'],member['member_id'],thread['thread_id'],sent['native_id'])).fetchall()
        if len(source)!=1:return None
        try:
            verified=verified_native_send(sent,dict(source[0]),epoch=self.store.thread_epoch(tx,thread),trade_day=day)
            stamp=verified and verified['sent_at']
            if stamp is None or datetime.fromtimestamp(stamp,ZoneInfo('Asia/Shanghai')).date().isoformat()!=day:return None
            body,basis=json.loads(sent['body_json']),json.loads(sent['basis_json'])
            if not isinstance(body,dict) or not isinstance(basis,dict) or body.get('kind')!='RECONFIRM' or basis.get('trade_day')!=day:return None
        except (ValueError,TypeError,UnicodeError,OverflowError,OSError):return None
        return {'command_id':sent['command_id'],'sent_at':stamp,'native_id':sent['native_id']}
    def _gate(self, tx, owner, member_id, basis, *, command_id=None, kind="REPLY"):
        # 写入口已持有 owner 锁；本轮授权比较只复用这次读数，派发前仍会重新进门。
        rows = self._authorization_rows(tx, owner, member_id)
        member, group, thread, control = rows
        if not self.store.thread_is_current(tx,thread):return 'COLLECTOR_ACCOUNT_CHANGED'
        foreign=tx.execute('SELECT p.member_id FROM xj2_peer p JOIN xj2_thread t ON t.thread_id=p.thread_id JOIN xj2_binding b ON b.owner_id=? WHERE p.group_id=? AND (t.owner_id<>b.owner_id OR t.account_uid<>b.account_uid OR t.workbench_id IS NULL OR t.workbench_id<>b.workbench_id) LIMIT 1',(owner,group['group_id'])).fetchone()
        if foreign:return 'COLLECTOR_ACCOUNT_CHANGED'
        reset=self.store._account_reset(tx,owner,thread['account_uid'],workbench_id=thread.get('workbench_id') or '')
        if reset and reset['state'] not in RESET_TERMINAL:return 'SESSION_RESET_IN_PROGRESS'
        if group['archived']:return 'AUTHORIZATION_ROUND_ARCHIVED'
        current = self._basis_from_rows(tx, owner, member_id, basis.get("group_volume_version") is not None, rows)
        if kind!='MANUAL' and self.current_day is not None and group['trade_day']!=self.current_day():
            return 'DAILY_ROLLOVER_REQUIRED'
        if set(basis) != set(current):
            return "INVALID_BASIS"
        if any(basis[key] != value for key, value in current.items() if key != "observed_watermark"):
            return "STALE_BASIS"
        if (type(basis["observed_watermark"]) is not int or
                not 0 <= basis["observed_watermark"] <= thread["analyzed_revision"]):
            return "INVALID_WATERMARK"
        if kind != "MANUAL" and (not control["send_allowed"] or not group["send_allowed"] or not member["send_allowed"] or group["state"] != "OPEN"):
            return "SENDING_PAUSED"
        if kind != "MANUAL" and self.store._analysis_pending(tx,thread):
            return "WAITING_ANALYSIS"
        if kind not in ("MANUAL","CLARIFY") and tx.execute("SELECT message_id FROM xj2_scope WHERE member_id=? AND relation IN ('UNRESOLVED','INVALID') LIMIT 1", (member_id,)).fetchone():
            return "UNRESOLVED_BOND_REFERENCE"
        if member["reconfirm_day"] and kind not in ("RECONFIRM","CLARIFY","MANUAL"):
            if kind!='SOCIAL' or self._reconfirmation_waiting(tx,owner,member,group,thread) is None:
                return "DAILY_RECONFIRMATION_REQUIRED"
        if kind in ('REPLY','HANDOFF_NOTICE') and self.store.cash_evidence_missing(tx,owner,member_id,'ofr' if group['our_side']=='BUY' else 'bid'):
            return 'CASH_CONVERSION_EVIDENCE_MISSING'
        if member["pending_command_id"] and member["pending_command_id"] != command_id:
            old=self._command(tx,owner,member["pending_command_id"])
            if not self._fresh_inbound_after_unknown(tx,thread,old,basis):
                return "MEMBER_HAS_PENDING_COMMAND"
        return None
    @staticmethod
    def _body(value):
        if not isinstance(value, dict) or set(value) - {"kind", "text", "our_price", "scope_members", "scope_prices", "scope_bases", "settlement_question", "handoff_notice"}:
            raise InvalidFact("Invalid validated reply body")
        if value.get("kind") not in ("REPLY", "RECONFIRM", "ASK_VOLUME", "CLARIFY", "SOCIAL", "INITIAL", "MANUAL", "HANDOFF_NOTICE"):
            raise InvalidFact("Invalid reply action")
        if not isinstance(value.get("text"), str) or not 1 <= len(value["text"].strip()) <= 1500:
            raise InvalidFact("Reply text is empty or too long")
        result = dict(value)
        if result['kind']=='HANDOFF_NOTICE' or 'handoff_notice' in result:
            marker=result.get('handoff_notice')
            if (result['kind']!='HANDOFF_NOTICE' or result.get('our_price') is not None
                    or any(key in result for key in ('scope_members','scope_prices','scope_bases'))
                    or not isinstance(marker,dict) or set(marker)!={'side','quote_revision','own_command_id','source_ids'}
                    or marker['side'] not in ('bid','ofr') or type(marker['quote_revision']) is not int or marker['quote_revision']<1
                    or not isinstance(marker['source_ids'],list) or len(marker['source_ids'])!=1):
                raise InvalidFact('Invalid server-owned handoff notice')
            identity(marker['own_command_id'],'own sent command')
            identity(marker['source_ids'][0],'acceptance source')
            validate_handoff_notice_text(result['text'])
        if 'settlement_question' in result:
            question=result['settlement_question']
            if (result['kind']!='CLARIFY' or result.get('our_price') is not None or 'scope_members' in result
                    or not isinstance(question,dict) or set(question)!={'side','quote_revision'}
                    or question['side'] not in ('bid','ofr') or type(question['quote_revision']) is not int
                    or question['quote_revision']<1):
                raise InvalidFact('Invalid server-owned settlement question')
        if result.get("our_price") is not None:
            result["our_price"] = Price.load(result["our_price"]).dump()
        if 'scope_members' in result:
            scope=result['scope_members']
            if not isinstance(scope,list) or not 1<=len(scope)<=50 or len(set(scope))!=len(scope):
                raise InvalidFact('Invalid multi-bond command scope')
            if result['kind'] not in ('INITIAL','MANUAL'):
                raise InvalidFact('Only an authorized initial or human message may span bonds')
            for key in ('scope_prices','scope_bases'):
                if not isinstance(result.get(key,{}),dict) or set(result.get(key,{}))-set(scope):
                    raise InvalidFact('Invalid scoped command metadata')
            result['scope_prices']={mid:Price.load(p).dump() for mid,p in result.get('scope_prices',{}).items()}
        return result
    def _scope_gate(self,tx,owner,member_id,basis,body,command_id=None):
        reason=self._gate(tx,owner,member_id,basis,command_id=command_id,kind=body['kind'])
        if reason:return reason
        first=self.store._member(tx,owner,member_id)
        if body['kind']=='HANDOFF_NOTICE' and not self._handoff_notice_current(tx,owner,member_id,body['handoff_notice']):
            return 'STALE_HANDOFF_NOTICE'
        question=body.get('settlement_question')
        if question:
            group=self.store._group(tx,owner,first['group_id'])
            quote=self.store._quote(tx,member_id,question['side'])
            if (question['side']!=('ofr' if group['our_side']=='BUY' else 'bid')
                    or quote.revision!=question['quote_revision'] or quote.price is None
                    or quote.price.kind not in ('NET_PRICE','DIRTY_PRICE') or quote.assertion!='QUOTE'
                    or quote.validity!='ACTIVE' or quote.confirmed_day!=group['trade_day'] or first['reconfirm_day']):
                return 'STALE_SETTLEMENT_QUESTION'
        for mid in body.get('scope_members',[]):
            if mid==member_id:continue
            member=self.store._member(tx,owner,mid)
            if member['thread_id']!=first['thread_id']:return 'CROSS_COUNTERPARTY_COMMAND'
            other=body.get('scope_bases',{}).get(mid)
            if other is None:return 'MISSING_SCOPED_BASIS'
            reason=self._gate(tx,owner,mid,other,command_id=command_id,kind=body['kind'])
            if reason:return reason
        return None
    def _handoff_evidence(self,tx,member_id,quotes,own,through):
        refs={own.get('message_id')} if own.get('message_id') else set()
        for quote in quotes.values():
            for field in ('price','volume_wan'):
                refs.update((quote.get('evidence') or {}).get(field,[]))
        return [self.store.message_row(row) for ref in sorted(refs)
                if (row:=self.store._history_message(tx,member_id,ref,through)) is not None]

    def _handoff_notice_current(self,tx,owner,member_id,marker,*,through=None):
        member=self.store._member(tx,owner,member_id);group=self.store._group(tx,owner,member['group_id'])
        thread=self.store._thread(tx,owner,member['thread_id'])
        through=thread['analyzed_revision'] if through is None else through
        own=json.loads(member['our_quote_json']);own['verified_sent']=False
        try:
            sent=self._command(tx,owner,own['command_id']);body=json.loads(sent['body_json'])
            source=self.store._history_message(tx,member_id,own['message_id'],through)
            linked=tx.execute('SELECT 1 FROM xj2_command_member WHERE command_id=? AND member_id=?',(sent['command_id'],member_id)).fetchone()
            price=body.get('scope_prices',{}).get(member_id) or (body.get('our_price') if sent['member_id']==member_id else None)
            verified=source and verified_native_send(sent,dict(source),epoch=self.store.thread_epoch(tx,thread),trade_day=group['trade_day'])
            own['verified_sent']=bool(linked and verified and verified['sent_at'] is not None and sent['thread_id']==thread['thread_id']
                and price==own['price'] and sent['native_id']==own['native_id'])
        except (ValueError,KeyError,TypeError):return False
        quotes={side:self.store._quote(tx,member_id,side).dump() for side in ('bid','ofr')}
        context={'member_id':member_id,'thread_id':thread['thread_id'],'bond_code':group['bond_code'],
                 'our_side':group['our_side'],'trade_day':group['trade_day'],'reconfirm_day':member['reconfirm_day'],
                 'boundary':json.loads(group['boundary_json']),'our_quote':own,'quotes':quotes,
                 'context':self.store._context(tx,member_id,through),
                 'handoff_evidence':self._handoff_evidence(tx,member_id,quotes,own,through)}
        return handoff_notice_source(context)==marker

    def _handoff_receipt_control(self,tx,owner,row,basis,body):
        """A real SENT notice transfers control, not acceptance of later facts."""
        member=self.store._member(tx,owner,row['member_id'])
        group=self.store._group(tx,owner,row['group_id'])
        thread=self.store._thread(tx,owner,row['thread_id'])
        if row['state'] not in ('PENDING','UNKNOWN'):return 'NOTICE_NOT_DISPATCHED'
        if json_digest(body)!=row['content_hash']:return 'NOTICE_CONTENT_CHANGED'
        if not self.store.thread_is_current(tx,thread):return 'COLLECTOR_ACCOUNT_CHANGED'
        if group['archived'] or self.store.group_is_retired(tx,owner,group['group_id']):return 'AUTHORIZATION_ROUND_ARCHIVED'
        reset=self.store._account_reset(tx,owner,thread['account_uid'],workbench_id=thread.get('workbench_id') or '')
        if reset and reset['state'] not in RESET_TERMINAL:return 'SESSION_RESET_IN_PROGRESS'
        if row['account_epoch']!=self.store.thread_epoch(tx,thread):
            return 'ACCOUNT_EPOCH_CHANGED'
        if self.current_day is not None and group['trade_day']!=self.current_day():return 'DAILY_ROLLOVER_REQUIRED'
        current=self._basis(tx,owner,row['member_id'],basis.get('group_volume_version') is not None)
        if set(basis)!=set(current):return 'INVALID_BASIS'
        facts={'member_version','group_volume_version','observed_watermark'}
        if any(basis[key]!=current[key] for key in current if key not in facts):return 'STALE_NOTICE_CONTROL'
        control=tx.execute('SELECT send_allowed FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()
        if not control['send_allowed'] or not group['send_allowed'] or not member['send_allowed'] or group['state']!='OPEN':
            return 'SENDING_PAUSED'
        return None

    def _insert(self,tx,owner,member_id,basis,request_id,body,expires_at):
        member=self.store._member(tx,owner,member_id)
        digest=json_digest(body)
        command_id=new_id()
        thread=self.store.require_current_thread(tx,owner,member['thread_id'])
        epoch=self.store.thread_epoch(tx,thread,require_complete=True)
        tx.execute("INSERT INTO xj2_command(command_id,request_id,member_id,group_id,thread_id,state,content_hash,body_json,basis_json,result_json,cancel_requested,created_at,expires_at,account_epoch) VALUES(?,?,?,?,?,'QUEUED',?,?,?,'{}',0,?,?,?)",
                   (command_id,request_id,member_id,member['group_id'],member['thread_id'],digest,encoded(body),encoded(basis),self.store.clock(),expires_at,epoch))
        for mid in set(body.get('scope_members',[]))|{member_id}:
            tx.execute('INSERT INTO xj2_command_member(command_id,member_id) VALUES(?,?)',(command_id,mid))
            tx.execute('UPDATE xj2_peer SET pending_command_id=? WHERE member_id=?',(command_id,mid))
        return command_id
    def _require_reply_lease(self, tx, owner, member_id, request_id, job_id, token):
        """Fence asynchronous B work inside the transaction that writes its outcome."""
        row=tx.execute("""SELECT j.state,j.lease_token,j.lease_until FROM xj2_reply_job j
            JOIN xj2_peer p ON p.member_id=j.member_id JOIN xj2_group g ON g.group_id=p.group_id
            WHERE j.job_id=? AND j.member_id=? AND j.request_id=? AND g.owner_id=?""",
            (job_id,member_id,request_id,owner)).fetchone()
        if (not row or row['state']!='RUNNING' or row['lease_token']!=token
                or row['lease_until']<=self.store.clock()):
            raise StaleDecision('Reply job lease is expired, replaced, or outside this request')

    def propose(self, owner, member_id, *, basis, request_id, proposal, validator, expires_at,
                reply_job_id=None, reply_lease_token=None, on_result=None):
        """Transaction B. A server-supplied validator runs BEFORE the DB lock.
        A failure creates an inspectable decision record, not a rollback of
        transaction A. Tests may supply a synthetic validator; production must
        provide actual semantic/price/quantity/text validation before wiring.
        """
        identity(request_id, "request id")
        if reply_job_id is not None or reply_lease_token is not None:
            identity(reply_job_id, 'reply job id')
            identity(reply_lease_token, 'reply lease token')
        if not callable(validator) or not isinstance(basis, dict):
            raise InvalidFact("A server-side validator and fixed decision basis are required")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at) or expires_at <= self.store.clock():
            raise InvalidFact("Command expiry must be in the future")
        body, error = None, None
        try:
            body = self._body(validator(proposal))
        except Exception as exc:
            error = {"reason": "REPLY_VALIDATION_FAILED", "error_type": type(exc).__name__}
        with self.store.write(owner) as tx:
            member = self.store._member(tx, owner, member_id)
            if reply_job_id is not None:
                self._require_reply_lease(tx,owner,member_id,request_id,reply_job_id,reply_lease_token)
            digest = json_digest(body) if body else None
            previous = tx.execute("SELECT command_id,content_hash,basis_json,state FROM xj2_command WHERE member_id=? AND request_id=?", (member_id, request_id)).fetchone()
            if previous:
                if digest != previous["content_hash"] or encoded(basis) != previous["basis_json"]:
                    raise InvalidFact("Idempotent request changed its text or factual basis")
                result={"state": previous["state"], "command_id": previous["command_id"], "replayed": True}
                return on_result(tx,result) if on_result else result
            reason = self._scope_gate(tx, owner, member_id, basis, body) if body else None
            if error is None and reason:
                error = {"reason": reason}
            decision_id, command_id = new_id(), None
            if error is None:
                command_id=self._insert(tx,owner,member_id,basis,request_id,body,expires_at)
            result = {"state": "REJECTED" if error else "QUEUED", "decision_id": decision_id,
                      "command_id": command_id, "error": error}
            tx.execute("INSERT INTO xj2_decision(decision_id,member_id,basis_json,state,result_json,created_at,command_id) VALUES(?,?,?,?,?,?,?)",
                       (decision_id, member_id, encoded(basis), result["state"], encoded(result), self.store.clock(), command_id))
            # A model decision, command and its lease outcome commit or roll back together.
            return on_result(tx,result) if on_result else result
    def _cancel_unsubmitted(self, tx, row, reason):
        tx.execute("UPDATE xj2_command SET state='CANCELLED',result_json=? WHERE command_id=? AND state='QUEUED'", (encoded({"reason": reason}), row["command_id"]))
        tx.execute("UPDATE xj2_peer SET pending_command_id=NULL WHERE pending_command_id=?", (row["command_id"],))
    def claim(self, owner, command_id):
        with self.store.write(owner) as tx:
            row = self._command(tx, owner, command_id)
            if row["state"] != "QUEUED":
                return None
            if row["expires_at"] <= self.store.clock():
                self._cancel_unsubmitted(tx, row, "EXPIRED_BEFORE_DISPATCH")
                return None
            body, basis = json.loads(row["body_json"]), json.loads(row["basis_json"])
            reason = self._scope_gate(tx, owner, row["member_id"], basis, body, command_id=command_id)
            if reason == "WAITING_ANALYSIS":
                return None
            if reason:
                self._cancel_unsubmitted(tx, row, reason)
                return None
            thread=self.store._thread(tx,owner,row['thread_id'])
            if row['account_epoch']!=self.store.thread_epoch(tx,thread):
                self._cancel_unsubmitted(tx,row,'ACCOUNT_EPOCH_CHANGED')
                return None
            # Context ACK/epoch rotation cannot prove an older native callback
            # has stopped. Keep a barrier across workbenches for this physical
            # account/counterparty, including retired owners. Only a boolean
            # escapes this check; old owners retain exclusive evidence access.
            busy = self._physical_busy(tx, thread, command_id, manual=row if body['kind'] in ('MANUAL','INITIAL') else None)
            if busy:
                return None
            thread = self.store._thread(tx, owner, row["thread_id"])
            binding=tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
            prefs=json.loads(binding['config_json']) if binding else {}
            peer=prefs.get('context_peers',{}).get(thread['peer_uid'],{})
            floor=peer.get('min_control_version',1)
            if type(floor) is not int or not 1<=floor<=2147483647:
                raise InvalidFact('Invalid collector control version floor')
            # A resumed seat can already have this conversation. Its stored
            # sequence may predate the collector's authenticated cancellation floor.
            dispatch_version=max(thread['dispatch_version']+1,floor)
            tx.execute('UPDATE xj2_thread SET dispatch_version=? WHERE thread_id=?',(dispatch_version,row['thread_id']))
            result = {"dispatch_watermark": thread["ingest_revision"],"source_watermark":thread['source_watermark'],
                      "dispatch_version":dispatch_version,"dispatch_claimed_at":self.store.clock()}
            tx.execute("UPDATE xj2_command SET state='PENDING',result_json=? WHERE command_id=?", (encoded(result), command_id))
            return {**row, "state": "PENDING", "body": body, "basis": basis, **result,
                    "account_uid": thread["account_uid"], "peer_uid": thread["peer_uid"]}
    def execution_permission(self, owner, command_id):
        """Host calls immediately before send; no false cancelled receipt on uncertainty."""
        with self.store.write(owner) as tx:
            row = self._command(tx, owner, command_id)
            if row["state"] != "PENDING" or row["cancel_requested"]:
                return False
            thread=self.store._thread(tx,owner,row['thread_id'])
            if row['account_epoch']!=self.store.thread_epoch(tx,thread):return False
            body=json.loads(row['body_json'])
            if self._physical_busy(tx, thread, command_id, manual=row if body['kind'] in ('MANUAL','INITIAL') else None):return False
            reason = self._scope_gate(tx, owner, row["member_id"], json.loads(row["basis_json"]), body, command_id=command_id)
            if reason or row["expires_at"] <= self.store.clock():
                tx.execute("UPDATE xj2_command SET cancel_requested=1 WHERE command_id=?", (command_id,))
                return False
            return True

    def _fresh_inbound_after_unknown(self, tx, thread, old, basis):
        """A new analyzed inbound may authorize a new reply, never replay or resolve the old send."""
        if (old['state']!='UNKNOWN' or old['thread_id']!=thread['thread_id']
                or old['account_epoch']!=self.store.thread_epoch(tx,thread)):
            return False
        result=json.loads(old['result_json'])
        if result.get('conflict') or result.get('native_id_conflict') or result.get('wire_renewal_review'):
            return False
        prior=result.get('dispatch_watermark',json.loads(old['basis_json']).get('observed_watermark'))
        through=basis.get('observed_watermark')
        if type(prior) is not int or type(through) is not int or not 0<=prior<through:
            return False
        return tx.execute("SELECT message_id FROM xj2_message WHERE thread_id=? AND direction='in' "
                          "AND kind='message' AND historical=0 AND ingest_revision>? AND ingest_revision<=? LIMIT 1",
                          (thread['thread_id'],prior,through)).fetchone() is not None

    def _physical_busy(self, tx, thread, command_id, *, manual=None):
        lock = ' FOR UPDATE' if tx.mysql else ''
        # The unique physical binding serializes claims with account handover.
        # Locking reads also avoid an older MySQL repeatable-read snapshot.
        binding = tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?' + lock,
                             (thread['account_uid'],)).fetchone()
        if (binding and binding['owner_id'] != thread['owner_id']
                or not self.store.thread_is_current(tx, thread)):return True
        sql=("SELECT c.* FROM xj2_command c JOIN xj2_thread t ON t.thread_id=c.thread_id "
             "WHERE t.account_uid=? AND t.peer_uid=? AND c.state IN ('PENDING','UNKNOWN') AND c.command_id<>?")
        current=manual if manual is not None else self._command(tx,thread['owner_id'],command_id)
        if current['account_epoch']!=self.store.thread_epoch(tx,thread):return True
        basis=json.loads(current['basis_json'])
        for old in tx.execute(sql+lock,(thread['account_uid'],thread['peer_uid'],command_id)).fetchall():
            # Only an independent request in the SAME retained authorization
            # scope may pass uncertainty. A retired group/context is not that scope.
            if (not binding or old['state']!='UNKNOWN' or old['thread_id']!=thread['thread_id']
                    or old['account_epoch']!=current['account_epoch'] or old['request_id']==current['request_id']
                    or self._retired(tx,thread['owner_id'],old)
                    or json.loads(old['basis_json']).get('binding_version')!=basis.get('binding_version')):
                return True
            if manual is None and not self._fresh_inbound_after_unknown(tx,thread,old,basis):return True
        return False

    def _record_native_send(self, tx, owner, row, native_id, occurred_at, *, historical=False):
        """Only an actual native receipt can become 'our last sent quote'."""
        thread = self.store._thread(tx, owner, row["thread_id"])
        member = self.store._member(tx, owner, row["member_id"])
        group = self.store._group(tx, owner, row["group_id"])
        body, basis = json.loads(row["body_json"]), json.loads(row["basis_json"])
        existing = tx.execute("SELECT message_id,text FROM xj2_message WHERE thread_id=? AND direction='out' AND native_id=?", (row["thread_id"], native_id)).fetchone()
        if existing and existing["text"] != body["text"]:
            raise InvalidFact("Native ID collides with a different sent text")
        if existing:
            message_id = existing["message_id"]
        else:
            message_id = "out_" + row["command_id"]
            revision = thread["ingest_revision"] + 1
            old_epoch=row['account_epoch']<self.store.thread_epoch(tx,thread)
            retired=self._retired(tx,owner,row)
            tx.execute("INSERT INTO xj2_message(message_id,thread_id,event_id,content_hash,source_seq,ingest_revision,direction,kind,text,native_id,occurred_at,received_at,trade_day,historical) VALUES(?,?,?,?,?,?,'out','message',?,?,?,?,?,?)",
                       (message_id, row["thread_id"], "command:" + row["command_id"], row["content_hash"], -1, revision,
                        body["text"], native_id, occurred_at, self.store.clock(), basis["trade_day"],int(old_epoch or retired or historical)))
            if retired:
                tx.execute('UPDATE xj2_thread SET ingest_revision=? WHERE thread_id=?',(revision,row['thread_id']))
            else:
                first = thread["pending_since"] if thread["pending_since"] is not None else self.store.clock()
                tx.execute("UPDATE xj2_thread SET ingest_revision=?,pending_since=?,last_ingest_at=? WHERE thread_id=?", (revision, first, self.store.clock(), row["thread_id"]))
        if historical:return
        for mid in set(body.get('scope_members',[]))|{row['member_id']}:
            member=self.store._member(tx,owner,mid)
            group=self.store._group(tx,owner,member['group_id'])
            if body['kind']!='MANUAL':
                linked=tx.execute("SELECT relation FROM xj2_scope WHERE message_id=? AND member_id=?",(message_id,mid)).fetchone()
                if not linked:tx.execute("INSERT INTO xj2_scope(message_id,member_id,relation) VALUES(?,?,'MENTION')",(message_id,mid))
            price=body.get('scope_prices',{}).get(mid) or (body.get('our_price') if mid==row['member_id'] else None)
            actual=json.loads(member['our_quote_json'])
            if price and occurred_at>=actual.get('sent_at',-1):
                actual={'price':price,'command_id':row['command_id'],'message_id':message_id,'native_id':native_id,'sent_at':occurred_at}
                tx.execute('UPDATE xj2_peer SET our_quote_json=?,version=version+1 WHERE member_id=?',(encoded(actual),mid))
            if body['kind'] not in ('SOCIAL','HANDOFF_NOTICE') and (member['waiting_since'] is None or occurred_at>=member['waiting_since']):
                tx.execute("UPDATE xj2_peer SET waiting_command_id=?,waiting_since=?,response_state='WAITING' WHERE member_id=?",(row['command_id'],occurred_at,mid))
            if body['kind']=='RECONFIRM' and basis['trade_day']==group['trade_day'] and member['reconfirm_day']==group['trade_day']:
                tx.execute('UPDATE xj2_peer SET reconfirm_command_id=? WHERE member_id=?',(row['command_id'],mid))
    def _native_time_current(self, tx, owner, row, source_context):
        if json_digest(json.loads(row['body_json']))!=row['content_hash']:return False
        if self._retired(tx,owner,row):return False
        thread=self.store._thread(tx,owner,row['thread_id'])
        binding=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        if binding:
            prefs=json.loads(binding['config_json'])
            wire=json.loads(row['result_json']).get('wire',{})
            if wire and any(wire.get(key)!=value for key,value in (
                    ('owner_user_id',owner),('account_uid',thread['account_uid']),
                    ('workbench_id',thread['workbench_id']),('peer_id',thread['peer_uid']),
                    ('command_id',row['command_id']),('content_hash',row['content_hash']),
                    ('account_epoch',row['account_epoch']))):return False
            if (binding['account_uid']!=thread['account_uid'] or binding['workbench_id']!=thread['workbench_id']
                    or wire.get('context_id')!=prefs.get('context_id')):return False
            if source_context is not None:
                if (source_context.get('historical') or source_context.get('workbench_id')!=thread['workbench_id']
                        or source_context.get('context_id')!=prefs.get('context_id')
                        or source_context.get('created_at',0)<prefs.get('context_started_at',0)):return False
        elif source_context is not None:return False
        return True

    @staticmethod
    def _adjudication_conflict(decision, status, native_id):
        return bool(decision.get('active') and status in ('SENT','FAILED','CANCELLED')
                    and (status!=decision['status'] or status=='SENT' and native_id!=decision.get('native_id')))

    @staticmethod
    def _native_time_evidence_id(owner, command_id, receipt_id, native_id, stamp, source_context):
        proof_scope = ({key:source_context.get(key) for key in ('workbench_id','context_id','historical')}
                       if source_context is not None else None)
        return json_digest([owner,command_id,'native_time',receipt_id,native_id,float(stamp),proof_scope])

    def _supplement_native_time(self, tx, owner, current_owner, row, result, receipt_id, native_id, stamp, received, source_context, *, pause_on_conflict=True):
        """Add time proof independently of delivery status and original receipt rows."""
        proof_id=self._native_time_evidence_id(owner,row['command_id'],receipt_id,native_id,stamp,source_context)
        if tx.execute('SELECT 1 FROM xj2_audit WHERE audit_id=?',(proof_id,)).fetchone():return
        body=json.loads(row['body_json'])
        source=tx.execute("SELECT * FROM xj2_message WHERE thread_id=? AND native_id=? AND direction='out'",
                          (row['thread_id'],row['native_id'])).fetchone()
        decision=result.get('adjudication',{})
        valid=(native_id==row['native_id'] and self._native_time_current(tx,owner,row,source_context)
               and source is not None and not source['historical'] and source['text']==body.get('text')
               and json_digest(body)==row['content_hash']
               and 0 < row['created_at'] <= stamp <= min(received,source['received_at'])
               and not self._adjudication_conflict(decision,'SENT',native_id))
        code='NATIVE_TIME_SCOPE_OR_RANGE_UNPROVEN'
        if valid:
            if row['sent_at'] is not None and row['sent_at']!=stamp:
                code='NATIVE_TIME_CONFLICT'
                if not result.get('native_time_conflict'):
                    result['native_time_conflict']=True
                    if pause_on_conflict:
                        self._pause_physical_peer(tx,owner,current_owner,row,code)
            else:
                code='NATIVE_TIME_VERIFIED'
                if row['sent_at'] is None:
                    tx.execute('UPDATE xj2_command SET sent_at=? WHERE command_id=? AND sent_at IS NULL',(stamp,row['command_id']))
                    for member in tx.execute('SELECT p.member_id,p.our_quote_json FROM xj2_peer p '
                            'JOIN xj2_command_member cm ON cm.member_id=p.member_id WHERE cm.command_id=?',(row['command_id'],)).fetchall():
                        actual=json.loads(member['our_quote_json'])
                        if actual.get('command_id')==row['command_id'] and actual.get('native_id')==row['native_id']:
                            actual['sent_at']=stamp
                            tx.execute('UPDATE xj2_peer SET our_quote_json=?,version=version+1 WHERE member_id=?',(encoded(actual),member['member_id']))
                result['native_time_proof']={'audit_id':proof_id,'native_id':row['native_id'],'occurred_at':stamp}
        record_audit(tx, proof_id, owner, 'native_time_evidence', row['command_id'], received,
                     {'receipt_id':receipt_id,'native_id':native_id,'occurred_at':stamp,'received_at':received,'source_context':source_context,'code':code})


    def _receipt_stamp(self, occurred_at):
        received = self.store.clock()
        stamp = received if occurred_at is None else occurred_at
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
            raise InvalidFact("Invalid native send timestamp")
        return received, stamp

    def _receipt_replay(self, tx, owner, command_id, row, result, receipts, receipt, receipt_id, status, native_id, occurred_at, stamp, received, source_context):
        original = tx.execute("SELECT data_json,created_at FROM xj2_audit WHERE audit_id=? AND owner_id=? AND kind='native_receipt' AND entity_id=?",(receipt_id,owner,command_id)).fetchone()
        repeated = receipt in receipts or original is not None
        new_time = False
        if status=='SENT' and occurred_at is not None:
            proof_id=self._native_time_evidence_id(owner,command_id,receipt_id,native_id,stamp,source_context)
            complete_time_seen = (original is not None and json.loads(original['data_json']).get('occurred_at')==stamp
                or tx.execute('SELECT 1 FROM xj2_audit WHERE audit_id=?',(proof_id,)).fetchone() is not None)
            # A three-field receipt replay may carry a newly verifiable
            # fourth dimension. Missing/invalid time never counts as proof.
            new_time = (not complete_time_seen and self._native_time_current(tx,owner,row,source_context)
                        and 0 < row['created_at'] <= stamp <= min(received,original['created_at'] if original else received))
        adjudication=result.get('adjudication',{})
        new_adjudication_conflict = (not repeated or new_time) and self._adjudication_conflict(adjudication,status,native_id)
        return original, repeated, new_time, new_adjudication_conflict

    def _receipt_supplement_only(self, tx, owner, current_owner, row, result, receipts, receipt, receipt_id, repeated, native_id, occurred_at, stamp, received, source_context, command_id):
        if not repeated:
            record_audit(tx, receipt_id, owner, 'native_receipt', command_id, received,
                         {**receipt,'occurred_at':occurred_at})
            result['receipts']=(receipts+[receipt])[-self.store.settings.receipt_window:]
        self._supplement_native_time(tx,owner,current_owner,row,result,receipt_id,native_id,stamp,received,source_context)
        tx.execute('UPDATE xj2_command SET result_json=? WHERE command_id=?',(encoded(result),command_id))
        return row['state']  # Time evidence never resolves UNKNOWN or replays a delivery conflict.

    def _receipt_resolve_state(self, row, result, status, native_id, native_conflict):
        terminal = {"SENT", "FAILED", "CANCELLED"}
        known = set(result.get("terminal_statuses", []))
        if row["state"] in terminal:
            known.add(row["state"])
        if status in terminal:
            known.add(status)
        adjudication=result.get('adjudication',{})
        if adjudication.get('active'):
            conflict = self._adjudication_conflict(adjudication,status,native_id)
            if conflict:adjudication['active']=False
        else:
            conflict = bool(result.get("conflict")) or len(known) > 1 or native_conflict
        if conflict:
            final = "UNKNOWN"
        elif row["state"] in terminal and status == "UNKNOWN":
            final = row["state"]
        else:
            final = status
        return final, conflict, known, terminal

    def _receipt_apply_handoff(self, tx, owner, row, result, basis, final, conflict, notice_reason, command_id, native_id):
        applied=final=='SENT' and not conflict and notice_reason is None
        if applied:
            changed=tx.execute("UPDATE xj2_peer SET send_allowed=0,control_version=control_version+1,waiting_command_id=NULL,waiting_since=NULL,response_state='NONE' WHERE member_id=? AND control_version=? AND send_allowed=1",
                               (row['member_id'],basis['member_control'])).rowcount
            applied=changed==1
            if applied:
                handoff={'state':'HANDOFF','reason':'ACCEPTED_QUOTE_NOTICE_SENT','command_id':command_id,'native_id':native_id}
                tx.execute('INSERT INTO xj2_decision(decision_id,member_id,basis_json,state,result_json,created_at,command_id) VALUES(?,?,?,?,?,?,?)',
                           (new_id(),row['member_id'],encoded(basis),'HANDOFF',encoded(handoff),self.store.clock(),command_id))
                self.store._cancel_commands(tx,member_id=row['member_id'],reason='HANDOFF_NOTICE_SENT')
        result['handoff_notice']={'applied':applied,'reason':None if applied else notice_reason or 'NATIVE_NOTICE_NOT_CURRENT_SENT'}
        tx.execute('UPDATE xj2_command SET result_json=? WHERE command_id=?',(encoded(result),command_id))

    def receipt(self, owner, command_id, *, account_uid, peer_uid, content_hash,
                status, evidence, native_id=None, occurred_at=None, source_context=None):
        """A native result is evidence, never permission to unpause automation."""
        if status not in ("SENT", "FAILED", "CANCELLED", "UNKNOWN"):
            raise InvalidFact("Unsupported delivery result")
        identity(evidence, "delivery evidence", 2000)
        if status == "SENT":
            identity(native_id, "native message id")
        received, stamp = self._receipt_stamp(occurred_at)
        with self._physical_write(owner, command_id) as (tx, current_owner):
            row = self._command(tx, owner, command_id)
            thread = self.store._thread(tx, owner, row["thread_id"])
            if (thread["account_uid"], thread["peer_uid"], row["content_hash"]) != (account_uid, peer_uid, content_hash):
                raise InvalidFact("Native receipt identity/content mismatch")
            result = json.loads(row["result_json"])
            receipt = {"status": status, "evidence": evidence, "native_id": native_id}
            receipts = list(result.get("receipts", []))
            receipt_id=json_digest([owner,command_id,receipt])
            original, repeated, new_time, new_adjudication_conflict = self._receipt_replay(
                tx, owner, command_id, row, result, receipts, receipt, receipt_id,
                status, native_id, occurred_at, stamp, received, source_context)
            if (status=='SENT' and row['native_id']==native_id and occurred_at is not None
                    and not new_adjudication_conflict
                    and (repeated or row['state'] not in ('FAILED','CANCELLED'))):
                return self._receipt_supplement_only(
                    tx, owner, current_owner, row, result, receipts, receipt, receipt_id,
                    repeated, native_id, occurred_at, stamp, received, source_context, command_id)
            if repeated and not new_time:return row["state"]
            # The compact projection is bounded; original evidence and replay
            # identity survive there being more than 64 subsequent observations.
            if not repeated:
                record_audit(tx, receipt_id, owner, 'native_receipt', command_id, self.store.clock(),
                             {**receipt,'occurred_at':occurred_at})
            native_conflict = status == "SENT" and row["native_id"] is not None and row["native_id"] != native_id
            notice_reason=None;notice_candidate=False;basis=None
            if status == "SENT" and row["native_id"] is None:
                body,basis=json.loads(row['body_json']),json.loads(row['basis_json'])
                if body.get('kind')=='HANDOFF_NOTICE':
                    notice_candidate=True
                    notice_reason=self._handoff_receipt_control(tx,owner,row,basis,body)
                historical=source_context is not None and not self._native_time_current(tx,owner,row,source_context)
                self._record_native_send(tx, owner, row, native_id, stamp, historical=historical)
                verified_stamp=stamp if not historical and occurred_at is not None and 0 < row['created_at'] <= stamp <= received else None
                tx.execute("UPDATE xj2_command SET native_id=?,sent_at=? WHERE command_id=?", (native_id, verified_stamp, command_id))
            final, conflict, known, terminal = self._receipt_resolve_state(row, result, status, native_id, native_conflict)
            newly_uncertain = conflict and row['state'] != 'UNKNOWN'
            if not repeated:receipts.append(receipt)
            result.update({"receipts": receipts[-self.store.settings.receipt_window:], "terminal_statuses": sorted(known),
                           "conflict": bool(result.get('conflict')) or conflict, "native_id_conflict": bool(result.get("native_id_conflict")) or native_conflict})
            if status=='SENT' and row['native_id'] is not None and occurred_at is not None:
                # Fresh evidence after a negative adjudication still reopens
                # delivery uncertainty below. Keep its independent time proof
                # without using it to resolve that UNKNOWN automatically.
                self._supplement_native_time(tx,owner,current_owner,row,result,receipt_id,native_id,stamp,received,source_context,
                                             pause_on_conflict=not newly_uncertain)
            tx.execute("UPDATE xj2_command SET state=?,result_json=? WHERE command_id=?", (final, encoded(result), command_id))
            if final in terminal:
                tx.execute("UPDATE xj2_peer SET pending_command_id=NULL WHERE pending_command_id=?", (command_id,))
            retired=self._retired(tx,owner,row)
            retired_closed = retired and row['state'] not in terminal and final in terminal
            if newly_uncertain or retired_closed:
                self._pause_physical_peer(tx,owner,current_owner,row,
                    'CONFLICTING_NATIVE_EVIDENCE' if newly_uncertain else 'RETIRED_COMMAND_RECONCILED',
                    skip_original=retired_closed and not conflict)
            if notice_candidate:
                self._receipt_apply_handoff(tx, owner, row, result, basis, final, conflict, notice_reason, command_id, native_id)
            return final
    def expire_pending(self, owner, command_id):
        """PENDING past expires_at + pending_grace_seconds becomes UNKNOWN for human adjudication."""
        with self.store.db.transaction(write=False) as tx:
            row = self._command(tx, owner, command_id)
            thread = self.store._thread(tx, owner, row['thread_id'])
        if row['state'] != 'PENDING' or row['expires_at'] > self.store.clock() - self.store.settings.pending_grace_seconds:
            return row['state']
        return self.receipt(owner, command_id, account_uid=thread['account_uid'], peer_uid=thread['peer_uid'],
                            content_hash=row['content_hash'], status='UNKNOWN', evidence='PENDING_TIMEOUT')
    def mark_unresponsive(self, owner):
        """One hour since an actual outbound question; never infers finality."""
        changed = []
        query = "SELECT p.member_id,p.thread_id,p.waiting_since FROM xj2_peer p JOIN xj2_group g ON g.group_id=p.group_id WHERE g.owner_id=? AND p.response_state='WAITING' AND p.waiting_since<=?"
        with self.store.db.transaction(write=False) as tx:
            if not tx.execute(query + " LIMIT 1", (owner, self.store.clock() - self.store.settings.unresponsive_seconds)).fetchone():
                return changed
        with self.store.write(owner) as tx:
            rows = tx.execute(query, (owner, self.store.clock() - self.store.settings.unresponsive_seconds)).fetchall()
            for row in rows:
                thread = self.store._thread(tx, owner, row["thread_id"])
                if thread["analyzed_revision"] != thread["ingest_revision"]:
                    continue
                tx.execute("UPDATE xj2_peer SET response_state='UNRESPONSIVE' WHERE member_id=? AND response_state='WAITING'", (row["member_id"],))
                changed.append(row["member_id"])
        return changed
