"""Synthetic collector controls for existing authenticated business/UI test fixtures."""
import base64
import hashlib
from relay.gateway_paths import CONTRACT
from relay.protocol import canonical

CAPABILITY='negotiation-v22-account-claim'


class FixtureAccountClaims:
    def __init__(self, keys, accounts, publish, clock, advance):
        self.keys, self.accounts, self.publish, self.clock = keys, accounts, publish, clock
        self.owners, self.generations, self.contexts, self.releases = {}, {}, {}, {}
        self.revision = 0
        self.advance = advance

    def advert(self, wb, uid):
        seat=self.owners.get((wb,uid))
        generation=self.generations.get((wb,uid),0)
        return (dict(state='occupied',consumer_id=seat[0],holder_id=seat[1],generation=generation)
                if seat else dict(state='free',generation=generation))

    def _reply(self, wb, uid, request, op, body):
        identity=['qtrade-account-claim-result-v1',self.keys.institution_id,wb,'qidian',uid,request['consumer_id']]
        route='xc'+base64.b32encode(hashlib.sha256(canonical(identity)).digest()).decode('ascii')[:18].lower()
        self.revision+=1
        self.publish(wb,uid,'manifest',dict(body,contract=CONTRACT,op=op,revision=self.revision,
                                          updated_at=self.clock()),route,self.clock())

    def handle(self, wb, uid, request, ledger, adapter, advertise):
        op=request.get('op')
        if op not in ('claim_account','sync_account_claims','release_account'):
            return False
        result={k:request[k] for k in ('consumer_id','holder_id','request_id')}
        if op=='sync_account_claims':
            self._reply(wb,uid,request,'account_claim_directory',dict(result,workbench_name='Collector '+wb,
                        accounts=list(self.accounts[wb].values())))
            return True
        key=(wb,uid);seat=(request['consumer_id'],request['holder_id'])
        owner=self.owners.get(key);gen=self.generations.get(key,0)
        def conflict(reason):
            self._reply(wb,uid,request,'account_claim_result',dict(result,status='conflict',generation=gen,reason=reason))
            return True
        if op=='release_account':
            reference=(seat,request['request_id'],request['expected_generation'],request.get('context_id'))
            if not owner and self.releases.get(key)==reference:
                self._reply(wb,uid,request,'account_claim_result',dict(result,status='released',generation=gen))
                return True
            if owner!=seat or request['expected_generation']!=gen or request.get('context_id')!=self.contexts[key][0]:
                return conflict('ACCOUNT_CLAIM_CHANGED')
            del self.owners[key];gen+=1
            self.generations[key]=gen;self.releases[key]=reference
            self._reply(wb,uid,request,'account_claim_result',dict(result,status='released',generation=gen))
        else:
            if owner and owner!=seat:return conflict('ACCOUNT_OCCUPIED')
            if not owner and request['expected_generation']!=gen:return conflict('ACCOUNT_CLAIM_CHANGED')
            if not owner and any(w==wb and u!=uid and pair[0]==seat[0] for (w,u),pair in self.owners.items()):
                return conflict('CONSUMER_HAS_ACCOUNT')
            version=request['context_version']
            if owner:
                context,old_version=self.contexts[key]
                if context!=request['context_id']:return conflict('ACCOUNT_CLAIM_CONTEXT_CHANGED')
                version=max(version,old_version)
            else:gen+=1
            state=ledger.activate_context(request['context_id'],version,published_source_highwater=adapter.store.source_highwater)
            self.contexts[key]=(state['context_id'],state['context_version'])
            self.owners[key]=seat;self.generations[key]=gen
            self._reply(wb,uid,request,'account_claim_result',dict(result,status='granted',generation=gen,
                        context_id=state['context_id'],context_version=state['context_version'],
                        renewal_challenge=request['renewal_challenge']))
            adapter.publish_manifest(dict(state,contract=CONTRACT,op='context_ready',
                                          renewal_challenge=request['renewal_challenge']))
        if uid in self.accounts[wb]:
            if owner!=self.owners.get(key):self.advance()
            self.accounts[wb][uid]['claim']=self.advert(wb,uid)
            advertise(wb)
        return True
