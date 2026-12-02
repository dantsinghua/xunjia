"""Account-claim control traffic. A pending selector never reads the shared business uplink."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from functools import cached_property

from relay.gateway_paths import CONTRACT, account_paths
from relay.institution_codec import InstitutionCodec
from relay.protocol import ProtocolError, digest, envelope

from . import account_claims as claims


def managed(row):
    return bool(row and ('claim' in row or claims.CAPABILITY in row.get('capabilities', ())))


class ClaimChannel:
    def __init__(self, runtime):
        self.runtime = runtime
        self.last_attempt = {}
        self.exchange_lock = threading.RLock()

    @cached_property
    def _installation_id(self):
        return claims.load_consumer_id(self.runtime.root)

    def consumer_id(self, owner):
        return digest(["account-claim-seat-v1",self._installation_id,owner])

    def holds_account(self, owner, wb, uid, prefs, row):
        """Cached authorized contacts remain readable during a temporary outage."""
        if not managed(row) and claims.KEY not in prefs:
            return True
        return bool(row and claims.claim_ready(
            prefs, self.consumer_id(owner), owner, wb, uid, row.get('claim')))

    def allowed(self, owner, wb, uid, prefs, row):
        if not managed(row) and claims.KEY not in prefs:
            return True
        return bool(row and row.get('available') and self.holds_account(owner,wb,uid,prefs,row))

    def permits_adapter(self, adapter):
        rt = self.runtime
        b = adapter.binding
        with rt.repository.db.transaction(write=False) as tx:
            stored=tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=? AND workbench_id=? AND account_uid=?',
                              (b.owner_user_id,b.workbench_id,b.account_uid)).fetchone()
        if not stored:return False
        prefs=json.loads(stored['config_json'])
        row = self.account(b.owner_user_id,b.workbench_id,b.account_uid)
        return (not prefs.get('claim_release') and prefs.get('claim_switch',{}).get('state')!='pending'
                and prefs.get('relay_institution_id')==rt.keys.institution_id
                and prefs.get('relay_wire_epoch')==adapter.wire_epoch
                and prefs.get('context_id') == adapter.context_id
                and prefs.get('context_version') == adapter.context_version
                and self.allowed(b.owner_user_id, b.workbench_id, b.account_uid, prefs, row))

    def catalog(self,owner):
        from . import seat_directory
        return seat_directory.catalog(self.runtime.directory,self.consumer_id(owner))

    def contacts(self,owner,wb,uid):
        from . import seat_directory
        return seat_directory.contacts(self.runtime.directory,self.consumer_id(owner),owner,wb,uid)

    def account(self,owner,wb,uid):
        for book in self.catalog(owner)['workbenches']:
            if book['workbench_id']==wb:
                return next((a for a in book['accounts'] if a['channel']=='qidian' and a['account_uid']==uid),None)
        return None

    def sync_directory(self,owner,*,opening=False):
        from . import seat_directory
        rt=self.runtime
        waiting=set()
        deadline=time.monotonic()+1.5
        for book in self.catalog(owner)['workbenches']:
            # A known route comes from an authenticated directory and survives a
            # missed shared heartbeat. The collector returns the whole workbench.
            candidates=[a for a in book['accounts'] if a['channel']=='qidian' and managed(a)]
            route=next((a for a in candidates if a['available']),candidates[0] if candidates else None)
            if route is None:continue
            wb,uid=book['workbench_id'],route['account_uid']
            scope=(rt.directory,self.consumer_id(owner),owner,wb,uid)
            if not opening:
                request=seat_directory.request(*scope,rt.clock())
                if request:self._exchange(wb,uid,owner,request)
                continue
            request=seat_directory.open_request(*scope,rt.clock())
            while True:
                if seat_directory.finish_open(*scope,request['request_id']):break
                self._exchange(wb,uid,owner,request)
                if seat_directory.finish_open(*scope,request['request_id']):break
                if time.monotonic()>=deadline:
                    waiting.add(wb)
                    break
                time.sleep(.25)
        return waiting

    def _exchange(self,wb,uid,owner,request):
        if self.exchange_lock.acquire(blocking=False):
            try:self._exchange_locked(wb,uid,owner,request)
            finally:self.exchange_lock.release()

    def _exchange_locked(self,wb,uid,owner,request):
        from . import seat_directory
        rt = self.runtime
        keys,directory=rt.keys,rt.directory
        if rt.changing or not rt._configuration_current():return
        client_for=rt._client_snapshot()
        result_path = claims.claim_reply_path(keys.institution_id, wb, 'qidian', uid, self.consumer_id(owner))
        client = client_for(result_path)
        binding = keys.binding(wb, uid, owner)
        codec = InstitutionCodec(binding, keys.owner_id, clock=rt.clock)
        # Claim and directory replies share a FIFO. Dispatch both, even when
        # a different operation caused the poll.
        received=False
        for _ in range(min(client.pending(), 16)):
            item = client.download()
            if item is None:
                break
            if rt.changing or rt.keys is not keys or rt.directory is not directory:return
            try:
                data = codec.unpack(item.content)
            except ProtocolError:
                continue
            p = data['payload']
            if (data['kind']!='manifest' or p.get('contract')!=CONTRACT or p.get('consumer_id')!=self.consumer_id(owner)
                    or p.get('holder_id')!=owner):continue
            if p.get('op')=='account_claim_directory':
                accepted=seat_directory.accept(directory,self.consumer_id(owner),owner,wb,uid,p)
            elif p.get('op')=='account_claim_result':
                b=rt.repository.binding_for(owner)
                accepted=b and self._apply(owner,(b['workbench_id'],b['account_uid']),(wb,uid),p)
            else:continue
            received=received or bool(accepted and p.get('request_id')==request['request_id'])
        if received or rt.changing or rt.keys is not keys or not rt._configuration_current():return
        # The request is saved before this call. After an ambiguous gateway result
        # repeat only the same control request, never a chat. Fresh envelopes let
        # the receiver re-emit a lost result without allocating another grant.
        key = (owner, wb, uid, request['op'])
        now = rt.clock()
        prior_id, prior_at = self.last_attempt.get(key, (None, 0))
        if prior_id == request['request_id'] and 0 <= now - prior_at < 10:
            return
        self.last_attempt[key] = (request['request_id'], now)
        message_id = 'claim-' + uuid.uuid4().hex
        data = envelope(binding, 'manifest', request, message_id=message_id,
                        created_at=now, expires_at=now + 60)
        client_for(account_paths(wb, uid)['downlink_path']).upload(message_id + '.bin', codec.pack(data))

    def progress(self, owner, wb, uid):
        rt = self.runtime
        binding = rt.repository.binding_for(owner)
        if not binding or (binding['workbench_id'], binding['account_uid']) != (wb, uid):
            return
        prefs = rt.repository.preferences(owner)
        prior=prefs.get(claims.KEY,{})
        rotating=bool(prior and prior.get('wire_epoch')!=prefs.get('relay_wire_epoch'))
        if (not prior or rotating) and not prefs.get('claim_switch'):
            row=self.account(owner,wb,uid)
            ad=claims.advertised_claim((row or {}).get('claim'))
            own=bool(ad and ad['state']=='occupied' and
                     (ad['consumer_id'],ad['holder_id'])==(self.consumer_id(owner),owner))
            retry_free=bool(rotating and prior.get('state')=='pending' and ad and ad['state']=='free')
            if (row and row['available'] and ad and (ad['state']=='legacy' or own or retry_free) and prefs.get('context_id')
                    and prefs.get('relay_institution_id')==rt.keys.institution_id):
                # Restart of the original binding: keep the stored context, epoch
                # and account. Only the collector can accept a legacy adoption.
                with rt.repository.write(owner) as tx:
                    bound=rt.repository.require_binding(tx,owner)
                    if (bound['workbench_id'],bound['account_uid'])!=(wb,uid) or json.loads(bound['config_json'])!=prefs:return
                    prefs,request=claims.begin_claim(prefs,self.consumer_id(owner),owner,wb,uid,ad,allow_legacy=True)
                    if request is None:return
                    tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs),owner))
                rt.install(owner,wb,uid)
        releasing = prefs.get('claim_release')
        record = prefs.get(claims.KEY, {})
        switch = prefs.get('claim_switch')
        source = (wb, uid)
        if releasing and releasing['state'] == 'pending':
            request = releasing['request']
        elif switch and switch['state']=='pending' and (not releasing or releasing['state']=='released'):
            wb,uid=switch['body']['workbench_id'],switch['body']['account_uid']
            record=switch['prefs'].get(claims.KEY,{})
            if record.get('state')!='pending':
                from .institution_selection import InstitutionSelection
                InstitutionSelection(rt.repository,rt.transport,rt)._complete_switch(owner,*source)
                return
            request=record['request']
        elif record.get('state') == 'pending':
            if record.get('wire_epoch')!=prefs.get('relay_wire_epoch'):return
            request = record['request']
        else:
            return
        self._exchange(wb,uid,owner,request)

    def _apply(self,owner,source,destination,payload):
        rt = self.runtime
        wb,uid=destination
        revoked_provisional=False
        with rt.repository.write(owner) as tx:
            row=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
            if row is None:return False
            if (row['workbench_id'], row['account_uid']) != source:
                return False
            prefs = json.loads(row['config_json'])
            release = prefs.get('claim_release')
            if destination!=source:
                switch=prefs.get('claim_switch')
                if not switch or (switch['body']['workbench_id'],switch['body']['account_uid'])!=destination:
                    return False
                target=switch['prefs']
                updated=claims.accept_claim(target,self.consumer_id(owner),owner,wb,uid,payload)
                if updated==target:return False
                switch['prefs']=updated
                if updated[claims.KEY]['state']=='conflict':switch['state']='conflict'
            elif release and release['state']=='pending':
                req = release['request']
                if any(payload.get(k) != req[k] for k in ('request_id', 'holder_id', 'consumer_id')):
                    return False
                generation = payload.get('generation')
                if payload.get('status') == 'released' and type(generation) is int and generation == req['expected_generation'] + 1:
                    prefs['claim_release']['state'] = 'released'
                    prefs[claims.KEY]['state'] = 'released'
                    prefs['context_ready'] = False
                elif (payload.get('status')=='conflict' and type(generation) is int and 0<=generation<2**63
                      and isinstance(payload.get('reason'),str) and re.fullmatch('[A-Z][A-Z0-9_]{0,79}',payload['reason'])):
                    prefs['claim_release']['state'] = 'conflict'
                    prefs['claim_switch']['state'] = 'conflict'
                else:
                    return False
            else:
                updated = claims.accept_claim(prefs, self.consumer_id(owner), owner, wb, uid, payload)
                if updated == prefs:
                    return False
                prefs = updated
                if prefs.pop('account_claim_provisional',False) and prefs[claims.KEY]['state']=='conflict':
                    from .fresh_state import clear_workspace
                    clear_workspace(tx,owner,clock=rt.clock)
                    rt.repository.audit(tx,owner,'institution_account_claim_denied',uid,
                                        {'workbench_id':wb,'request':prefs[claims.KEY]['request'],'result':payload})
                    tx.execute('DELETE FROM xj2_binding WHERE owner_id=?',(owner,))
                    revoked_provisional=True
            if not revoked_provisional:
                tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',
                           (json.dumps(prefs, ensure_ascii=False), owner))
        with rt._lock:
            current=rt.repository.binding_for(owner)
            if current and (current['workbench_id'],current['account_uid'])==source:
                rt.install(owner,*source)
            elif revoked_provisional and current is None:
                rt.transport.adapters.pop((owner,uid,'oss'),None)
        return True
