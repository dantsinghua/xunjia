"""Independent consumers share the physical account, never one another's local proof."""
import concurrent.futures
import json
import multiprocessing
import os

import pytest

from server.account_claims import KEY, accept_claim, advertised_claim, begin_claim, claim_ready, claim_reply_path, load_consumer_id


SITE='site-158'
USER='成交员甲'
WB='qa-desk'
UID='300000100'
SCOPE=(SITE,USER,WB,UID)
PREFS={'context_id':'ctx-one','context_version':3,'relay_wire_epoch':'b'*32,
       'context_ready':True,'private_business':{'tag':'keep'},'send_allowed':False}


def free(g=0):
    return dict(state='free',consumer_id='',holder_id='',generation=g)


def held(g=1,consumer=SITE,holder=USER):
    return dict(state='occupied',consumer_id=consumer,holder_id=holder,generation=g)


def ack(request,*,advert=None,status='granted'):
    directory=advert or held()
    return {**{k:request[k] for k in ('contract','request_id','consumer_id','holder_id','context_id','context_version','renewal_challenge')},
            'op':'account_claim_result','generation':directory['generation'],'status':status}


def persist(obj):
    return json.loads(json.dumps(obj))


def test_first_use_identity_is_atomic_and_survives_multiple_processes(tmp_path):
    root=tmp_path/'private'
    with concurrent.futures.ProcessPoolExecutor(max_workers=3,mp_context=multiprocessing.get_context('spawn')) as pool:
        ids=list(pool.map(load_consumer_id,[root]*6))
    assert len(set(ids))==1 and ids[0]==load_consumer_id(root)
    assert len(list(root.iterdir()))==1
    path=next(root.iterdir())
    assert path.stat().st_mode & 0o777==0o600
    assert load_consumer_id(tmp_path/'another')!=ids[0]


@pytest.mark.parametrize('fault',['link','invalid','permissions','hardlink'])
def test_bad_identity_never_silently_replaced(tmp_path,fault):
    original=load_consumer_id(tmp_path);path=next(tmp_path.iterdir())
    if fault=='link':
        path.unlink();(tmp_path/'foreign').write_text(json.dumps(original));path.symlink_to(tmp_path/'foreign')
    elif fault=='invalid':path.write_text('{"wrong":1}')
    elif fault=='hardlink':os.link(path,tmp_path/'alias')
    else:path.chmod(0o644)
    with pytest.raises((OSError,ValueError)):load_consumer_id(tmp_path)


@pytest.mark.parametrize('directory',[None,{}, {'state':'free','generation':False},
    {'state':'free','generation':1,'consumer_id':'somebody','holder_id':''},
    {'state':'occupied','generation':-1,'consumer_id':SITE,'holder_id':USER},held(5,'other-site',USER),held(5,SITE,'other-user')])
def test_missing_and_foreign_directory_never_grants(directory):
    after,request=begin_claim(PREFS,*SCOPE,directory)
    assert request is None and not claim_ready(after,*SCOPE,directory)
    assert after['private_business']==PREFS['private_business'] and not after['send_allowed']


def test_retry_and_full_process_restart_keep_same_request_and_original_workspace():
    prefs,req=begin_claim(PREFS,*SCOPE,free())
    assert not claim_ready(prefs,*SCOPE,held())
    after,retry=begin_claim(persist(prefs),*SCOPE,free())
    assert req==retry and after==prefs
    assert begin_claim(after,*SCOPE,held())==(after,req)  # Collector acquired; ACK still lost.
    accepted=accept_claim(after,*SCOPE,ack(req))
    assert accept_claim(accepted,*SCOPE,ack(req)) is accepted
    assert claim_ready(persist(accepted),*SCOPE,held())
    assert not claim_ready(accepted,*SCOPE,free())
    assert not claim_ready(accepted,*SCOPE,held(1,'another-site',USER))
    assert begin_claim(accepted,*SCOPE,held())==(accepted,None)
    assert {k:v for k,v in accepted.items() if k!=KEY}=={**PREFS,'context_ready':False}
    refreshed,fresh_req=begin_claim(accepted,*SCOPE,held(),refresh=True)
    assert fresh_req!=req and fresh_req['expected_generation']==1
    assert not claim_ready(refreshed,*SCOPE,held())
    assert accept_claim(refreshed,*SCOPE,ack(req))==refreshed
    assert claim_ready(accept_claim(refreshed,*SCOPE,ack(fresh_req)),*SCOPE,held())


@pytest.mark.parametrize('change',[{'op':'context_ready'},{'consumer_id':'other-site'},{'holder_id':'B'},
    {'request_id':'f'*32},{'generation':True},{'context_id':'ctx-old'},
    {'context_version':False},{'renewal_challenge':'e'*32}])
def test_unrelated_ack_cannot_be_used_as_proof(change):
    prefs,req=begin_claim(PREFS,*SCOPE,free())
    assert accept_claim(prefs,*SCOPE,{**ack(req),**change}) is prefs
    assert not claim_ready(prefs,*SCOPE,held())


def test_flat_collector_conflict_is_sticky_for_this_exact_request():
    prefs,req=begin_claim(PREFS,*SCOPE,free())
    accepted=accept_claim(prefs,*SCOPE,ack(req))
    conflict={**{k:req[k] for k in ('contract','request_id','consumer_id','holder_id')},
              'op':'account_claim_result','status':'conflict','reason':'ACCOUNT_CLAIM_CHANGED','generation':2}
    denied=accept_claim(accepted,*SCOPE,conflict)
    assert not claim_ready(denied,*SCOPE,held()) and denied[KEY]['reason']=='ACCOUNT_CLAIM_CHANGED'
    assert accept_claim(denied,*SCOPE,ack(req)) is denied


def test_stale_directory_context_rotation_and_independent_consumers():
    prefs,req=begin_claim(PREFS,*SCOPE,free(6))
    accepted=accept_claim(prefs,*SCOPE,ack(req,advert=held(7)))
    assert claim_ready(accepted,*SCOPE,held(7))
    assert begin_claim(accepted,*SCOPE,free(0))==(accepted,None)
    for stale in ({**accepted,'context_id':'different'}, {**accepted,'context_version':4},
                  {**accepted,'relay_wire_epoch':'a'*32}):
        assert not claim_ready(stale,*SCOPE,held(7))
    b=('local-station',USER,WB,UID)
    b_prefs,b_req=begin_claim(PREFS,*b,free(6))
    assert b_req['request_id']!=req['request_id']
    assert accept_claim(b_prefs,*b,ack(req,advert=held(7))) is b_prefs
    b_prefs,blocked=begin_claim(b_prefs,*b,held(7))
    assert blocked is None and not claim_ready(b_prefs,*b,held(7))

def test_legacy_adoption_requires_existing_binding_and_installs_authoritative_version():
    legacy={'state':'legacy','generation':0,'context_sha256':'a'*64}
    refused, req=begin_claim(PREFS,*SCOPE,legacy)
    assert req is None and refused[KEY]['state']=='legacy'
    pending,req=begin_claim(PREFS,*SCOPE,legacy,allow_legacy=True)
    assert begin_claim(pending,*SCOPE,legacy)==(pending,req)
    assert (req['context_id'],req['context_version'])==(PREFS['context_id'],PREFS['context_version'])
    raised={**ack(req),'context_version':15}
    accepted=accept_claim(pending,*SCOPE,raised)
    assert accepted['context_version']==15 and accepted['private_business']==PREFS['private_business']
    assert claim_ready(persist(accepted),*SCOPE,held()) and not claim_ready({**accepted,'context_version':14},*SCOPE,held())
    assert accept_claim(accepted,*SCOPE,raised) is accepted
    assert accept_claim(pending,*SCOPE,{**raised,'context_version':1}) is pending


def test_dedicated_result_uses_entire_collector_routing_scope():
    import base64
    import hashlib
    from relay.protocol import canonical
    args=('qa-institution',WB,'qidian',UID,SITE)
    reference='xc'+base64.b32encode(hashlib.sha256(canonical(['qtrade-account-claim-result-v1',*args])).digest()).decode()[:18].lower()
    assert claim_reply_path(*args)==reference
    for i in range(len(args)):
        changed=list(args);changed[i]+='2'
        assert claim_reply_path(*changed)!=reference


def test_unrelated_users_at_a_single_local_consumer_have_independent_account_states():
    other=(SITE,'另一用户',WB,'300000101')
    a,ac=begin_claim(PREFS,*SCOPE,free());b,bc=begin_claim(PREFS,*other,free())
    assert ac['consumer_id']==bc['consumer_id'] and ac['holder_id']!=bc['holder_id']
    got=accept_claim(b,*other,ack(bc))
    assert claim_ready(got,*other,held(holder=other[1]))
    assert not claim_ready(a,*SCOPE,held()) and accept_claim(a,*SCOPE,ack(bc)) is a


def test_only_advancing_fence_attested_for_current_grant_can_override_original_version():
    pending,req=begin_claim(PREFS,*SCOPE,free())
    confirmed=accept_claim(pending,*SCOPE,ack(req))
    advanced={**confirmed,'context_version':8,
              'claim_fence_version':{'request_id':req['request_id'],'version':8}}
    assert claim_ready(persist(advanced),*SCOPE,held())
    for change in ({'context_version':7},{'context_id':'different'},
                   {'claim_fence_version':{'request_id':'f'*32,'version':8}},
                   {'claim_fence_version':{'request_id':req['request_id'],'version':9}},
                   {'context_version':2,'claim_fence_version':{'request_id':req['request_id'],'version':2}}):
        assert not claim_ready({**advanced,**change},*SCOPE,held())
    assert not claim_ready(advanced,*SCOPE,held(2))
    assert not claim_ready(advanced,*SCOPE,held(holder='其他人'))
