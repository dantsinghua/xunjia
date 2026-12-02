"""Independent web workers sharing only durable bindings and authenticated collector results."""
import json
import threading
import time
from types import SimpleNamespace as NS

import pytest

from relay.file_gateway import GatewayAuth
from relay.gateway_paths import CONTRACT, InstitutionKeys, account_paths
from server import account_claims
from server.institution_claim_channel import ClaimChannel
from server.institution_selection import InstitutionSelection
from server.negotiation.application_store import ApplicationStore
from server.retained_directory import InstitutionDirectory


WB='workbench'
SOURCE='300000181'
DEST='300000182'
FREE={'state':'free','generation':0}


def result(request,status,*,generation=1,reason='ACCOUNT_OCCUPIED'):
    body={k:request[k] for k in ('consumer_id','holder_id','request_id')}
    body.update(contract=CONTRACT,op='account_claim_result',status=status,generation=generation)
    if status=='granted':
        body.update({k:request[k] for k in ('context_version','context_id','renewal_challenge')})
    elif status=='conflict':
        body['reason']=reason
    return body


class Runtime:
    """Real directory and business databases; delivery order is driven explicitly at the decoded envelope boundary."""
    configured=True
    config={}
    changing=False
    clock=staticmethod(time.time)
    def __init__(self,repo,path,keys):
        self.root=path;self.repository=repo;self.keys=keys;self._lock=threading.RLock()
        self.directory=InstitutionDirectory(path/'directory.db',keys)
        self.transport=NS(adapters={})
        self.claims=ClaimChannel(self)
        self.claims._exchange=lambda *args:None
        self.selection=InstitutionSelection(repo,self.transport,self)
    def _credential_tags(self,*args):return {'relay_institution_id':self.keys.institution_id}
    def current_adapter(self,owner):return None
    def adapter(self,*args,**kwargs):return NS(context_ready=False)
    def install(self,owner,wb,uid):self.attach(owner,uid,self.adapter())
    def attach(self,owner,uid,adapter):self.transport.adapters[owner,uid,'oss']=adapter
    def availability(self,wb,uid,*,owner):
        return {'ready':self.claims.account(owner,wb,uid)['available']}
    def online(self,wb,uid,*,owner):return self.availability(wb,uid,owner=owner)['ready']
    def _failed(self,name,exc):raise exc


def publish(rt,revision,source,target):
    accounts=[{'channel':'qidian','account_uid':uid,'account_id':slot,'online':True,
               'paths':account_paths(WB,uid),'capabilities':[account_claims.CAPABILITY,'negotiation-v22-watermark'],
               'claim':claim} for uid,slot,claim in ((SOURCE,'slot1',source),(DEST,'slot2',target))]
    return rt.directory.put({'kind':'manifest','account_uid':'directory','owner_user_id':rt.keys.owner_id,
        'workbench_id':WB,'payload':{'contract':CONTRACT,'op':'directory','accounts':accounts,
                                    'revision':revision,'updated_at':time.time(),'workbench_name':WB}})


def choose(rt,owner,uid,version):
    return rt.selection.select(owner,{'workbench_id':WB,'account_uid':uid,'expected_version':version})


def claim(rt,owner):
    return rt.repository.preferences(owner)[account_claims.KEY]['request']


def apply(rt,owner,src,dst,message):
    return rt.claims._apply(owner,(WB,src),(WB,dst),message)


def occupied(rt,owner):
    return {'state':'occupied','generation':1,'consumer_id':rt.claims.consumer_id(owner),'holder_id':owner}


def audit(repo,owner,kind):
    with repo.db.transaction(write=False) as tx:
        return [json.loads(r['data_json']) for r in tx.execute(
            'SELECT data_json FROM xj2_audit WHERE owner_id=? AND kind=?',(owner,kind)).fetchall()]


@pytest.fixture
def workers(tmp_path):
    db='sqlite:///'+str(tmp_path/'business.sqlite')
    repo=ApplicationStore(db,initialize=True)
    root=tmp_path/'private';root.mkdir()
    keys=InstitutionKeys.from_auth(GatewayAuth('fixture',b'1234567890abcdef'))
    first=Runtime(repo,root,keys);second=Runtime(ApplicationStore(db),root,keys)
    assert first.claims.consumer_id('alice')==second.claims.consumer_id('alice')
    assert first.claims.consumer_id('alice')!=second.claims.consumer_id('bob')
    publish(first,1,FREE,FREE)
    return first,second


def test_competing_first_binding_releases_its_local_reservation_after_the_collector_denies_it(workers):
    a,b=workers;repo=a.repository
    choose(a,'alice',SOURCE,0)
    assert apply(a,'alice',SOURCE,SOURCE,result(claim(a,'alice'),'granted'))
    publish(a,2,occupied(a,'alice'),FREE)
    choose(a,'alice',DEST,1)  # A still holds the source locally while releasing it on the collector.
    choose(b,'bob',DEST,0)    # B can commit its first provisional local binding meanwhile.
    bp=repo.preferences('bob')
    assert bp['account_claim_provisional'] is True
    b_req=bp[account_claims.KEY]['request']
    intent=repo.preferences('alice')
    assert apply(a,'alice',SOURCE,SOURCE,result(intent['claim_release']['request'],'released',generation=2))
    a_req=intent['claim_switch']['prefs'][account_claims.KEY]['request']
    assert apply(a,'alice',SOURCE,DEST,result(a_req,'granted'))
    publish(a,3,{'state':'free','generation':2},occupied(a,'alice'))
    a.selection._complete_switch('alice',WB,SOURCE)
    assert repo.binding_for('alice')['account_uid']==SOURCE and repo.binding_for('bob')['account_uid']==DEST
    denial=result(b_req,'conflict')
    assert not apply(b,'bob',DEST,DEST,{**denial,'request_id':'0'*32})
    assert repo.binding_for('bob')['account_uid']==DEST and not audit(repo,'bob','institution_account_claim_denied')
    assert apply(b,'bob',DEST,DEST,denial)
    assert repo.binding_for('bob') is None
    history=audit(repo,'bob','institution_account_claim_denied')
    assert len(history)==1 and history[0]['request']==b_req and history[0]['result']==denial
    assert audit(repo,'bob','workspace_retired') and not apply(b,'bob',DEST,DEST,denial)
    a.selection._complete_switch('alice',WB,SOURCE)
    assert repo.binding_for('alice')['account_uid']==DEST and repo.preferences('alice')[account_claims.KEY]['state']=='held'
    a.selection._complete_switch('alice',WB,SOURCE)
    assert len(audit(repo,'alice','workspace_reset'))==1 and len(audit(repo,'bob','institution_account_claim_denied'))==1


@pytest.mark.parametrize('prior',['previous-grant','existing-binding'])
def test_correlated_refusal_preserves_an_established_or_migrating_workspace(workers,prior):
    a,_=workers;repo=a.repository
    if prior=='previous-grant':
        choose(a,'alice',SOURCE,0)
        req=claim(a,'alice')
        assert apply(a,'alice',SOURCE,SOURCE,result(req,'granted'))
    else:
        repo.bind_account('alice',SOURCE,WB)
        prefs={'context_id':'original','context_version':100,'relay_institution_id':a.keys.institution_id,'relay_contract':CONTRACT}
        pending,req=account_claims.begin_claim(prefs,a.claims.consumer_id('alice'),'alice',WB,SOURCE,
                        {'state':'legacy','generation':0,'context_sha256':'c'*64},allow_legacy=True)
        repo.save_preferences('alice',pending)
    assert not repo.preferences('alice').get('account_claim_provisional')
    assert apply(a,'alice',SOURCE,SOURCE,result(req,'conflict'))
    assert repo.binding_for('alice')['account_uid']==SOURCE
    assert repo.preferences('alice')[account_claims.KEY]['state']=='conflict'
    assert not audit(repo,'alice','workspace_retired') and not audit(repo,'alice','institution_account_claim_denied')


@pytest.mark.parametrize('already_granted',[True,False])
def test_both_held_and_unreceived_initial_intents_refresh_after_wire_key_rotation(workers,already_granted):
    from server.institution_runtime import InstitutionRuntime
    a,b=workers;repo=a.repository
    choose(a,'alice',SOURCE,0)
    first=claim(a,'alice')
    if already_granted:
        assert apply(a,'alice',SOURCE,SOURCE,result(first,'granted'))
        publish(a,2,occupied(a,'alice'),FREE)
    previous=repo.preferences('alice')
    with repo.write('alice') as tx:
        InstitutionRuntime._rotate_wire_epoch(a,tx,'e'*32,{})
    b.claims.progress('alice',WB,SOURCE)
    after=repo.preferences('alice')
    assert after[account_claims.KEY]['wire_epoch']==after['relay_wire_epoch']=='e'*32
    assert after['context_id']==previous['context_id'] and after['context_version']==previous['context_version']
    assert after[account_claims.KEY]['request']['request_id']!=first['request_id']
    assert after[account_claims.KEY]['state']=='pending' and not after['context_ready']
    assert not apply(b,'alice',SOURCE,SOURCE,result(first,'granted'))


def test_stale_adapter_on_second_worker_cannot_fall_back_to_previous_unclaimed_permissions(workers):
    a,b=workers;repo=a.repository
    choose(a,'alice',SOURCE,0)
    saved=repo.preferences('alice')
    stale=NS(binding=NS(owner_user_id='alice',workbench_id=WB,account_uid=SOURCE),managed_claim=False,
             switching=False,wire_epoch=saved.get('relay_wire_epoch'),context_id=saved['context_id'],
             context_version=saved['context_version'])
    # The worker's historical directory lacks claim support. The current durable binding already requires it.
    b.claims.account=lambda *args:{'account_uid':SOURCE,'available':True,'capabilities':['negotiation-v22-watermark']}
    assert not b.claims.permits_adapter(stale)
    with repo.write('alice') as tx:tx.execute('DELETE FROM xj2_binding WHERE owner_id=?',('alice',))
    assert not b.claims.permits_adapter(stale)


def test_malformed_release_conflict_cannot_finish_a_switch_or_discard_the_source(workers):
    a,b=workers;repo=a.repository
    choose(a,'alice',SOURCE,0)
    assert apply(a,'alice',SOURCE,SOURCE,result(claim(a,'alice'),'granted'))
    publish(a,2,occupied(a,'alice'),FREE);choose(a,'alice',DEST,1)
    initial=repo.preferences('alice')
    refusal=result(initial['claim_release']['request'],'conflict')
    for field in ('generation','reason'):
        assert not apply(b,'alice',SOURCE,SOURCE,{k:v for k,v in refusal.items() if k!=field})
        assert repo.preferences('alice')==initial
    assert apply(b,'alice',SOURCE,SOURCE,refusal)
    assert repo.binding_for('alice')['account_uid']==SOURCE
    assert repo.preferences('alice')['claim_switch']['state']=='conflict'
    assert not audit(repo,'alice','workspace_retired')
