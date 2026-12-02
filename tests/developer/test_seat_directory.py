import concurrent.futures

import pytest

from relay.file_gateway import GatewayAuth
from relay.gateway_paths import CONTRACT, InstitutionKeys, account_paths
from server.retained_directory import InstitutionDirectory
from server import seat_directory as seats

SITE='consumer-one'
OWNER='测试用户'
WB='test-desktop'
UID='300000001'
OTHER='300000002'


@pytest.fixture
def directory(tmp_path):
    keys=InstitutionKeys.from_auth(GatewayAuth('local-only',b'0123456789abcdef'))
    return InstitutionDirectory(tmp_path/'directory.sqlite',keys,clock=lambda:1000.)


def account(uid=UID,wb=WB,*,online=True,slot='slot',claim=None):
    row={'channel':'qidian','account_uid':uid,'account_id':slot,'online':online,'paths':account_paths(wb,uid),
         'capabilities':['negotiation-v22-account-claim']}
    if claim is not None:row['claim']=claim
    return row


def global_book(d,accounts,stamp,rev,wb=WB):
    env={'kind':'manifest','owner_user_id':d.keys.owner_id,'workbench_id':wb,'account_uid':'directory',
         'payload':{'contract':CONTRACT,'op':'directory','revision':rev,'updated_at':stamp,'workbench_name':wb,'accounts':accounts}}
    assert d.put(env)


def payload(req,accounts,stamp,rev):
    return {**req,'op':'account_claim_directory','revision':rev,'updated_at':stamp,'workbench_name':WB,'accounts':accounts}


def push(d,accounts,stamp,rev,*,uid=UID,wb=WB,site=SITE,owner=OWNER):
    req=seats.request(d,site,owner,wb,uid,d.clock(),force=True)
    return seats.accept(d,site,owner,wb,uid,payload(req,accounts,stamp,rev))


def rows(catalog):
    return {(book['workbench_id'],a['account_uid']):a for book in catalog['workbenches'] for a in book['accounts']}


def test_global_is_preserved_newer_full_seat_retires_removed_accounts(directory):
    d=directory;global_book(d,[account(),account(OTHER,slot='slot2')],980,35)
    old=d.catalog()
    assert push(d,[account(OTHER,slot='slot2')],995,1)
    assert set(rows(seats.catalog(d,SITE)))=={(WB,OTHER)}
    assert d.catalog()==old and seats.catalog(d,'other-consumer')==old
    global_book(d,[account()],998,36)
    assert set(rows(seats.catalog(d,SITE)))=={(WB,UID)}


def test_monotonic_within_queried_account_but_not_across_query_accounts(directory):
    d=directory
    assert push(d,[account()],990,10_000)
    assert push(d,[account(OTHER)],993,1,uid=OTHER,owner='另一用户')
    assert set(rows(seats.catalog(d,SITE)))=={(WB,OTHER)}
    for rev,stamp in [(9999,997),(10001,989),(10000,991)]:
        assert not push(d,[account()],stamp,rev)
        assert set(rows(seats.catalog(d,SITE)))=={(WB,OTHER)}
    assert push(d,[account()],995,10001)


def test_idempotence_throttling_force_and_restart(directory):
    d=directory;req=seats.request(d,SITE,OWNER,WB,UID,1000)
    d2=InstitutionDirectory(d.path,d.keys,clock=d.clock)
    assert seats.request(d2,SITE,OWNER,WB,UID,2000,force=True)==req
    ans=payload(req,[account()],1000,1)
    assert seats.accept(d2,SITE,OWNER,WB,UID,ans)
    assert seats.accept(d,SITE,OWNER,WB,UID,ans)
    assert seats.request(d,SITE,OWNER,WB,UID,1009) is None
    next_req=seats.request(d,SITE,OWNER,WB,UID,1009,force=True)
    assert next_req!=req
    assert not seats.accept(d,SITE,OWNER,WB,UID,{**ans,'revision':2})
    assert seats.accept(d,SITE,OWNER,WB,UID,payload(next_req,[account()],1000,1))
    assert seats.request(d,SITE,OWNER,WB,UID,1019)['request_id']!=next_req['request_id']


@pytest.mark.parametrize('change',[
    {'op':'directory'},{'request_id':'wrong'},{'consumer_id':'other-consumer'},{'holder_id':'其他用户'},
    {'revision':True},{'revision':0},{'updated_at':float('nan')},{'updated_at':1061},
    {'accounts':[account(),account()]},{'accounts':[{**account(),'paths':account_paths(WB,OTHER)}]},
])
def test_invalid_or_misrouted_snapshot_cannot_modify_either_source(directory,change):
    d=directory;global_book(d,[account()],995,1);before=d.catalog()
    req=seats.request(d,SITE,OWNER,WB,UID,1000)
    bad={**payload(req,[account(OTHER)],998,1),**change}
    assert not seats.accept(d,SITE,OWNER,WB,UID,bad)
    assert seats.catalog(d,SITE)==before and d.catalog()==before


def test_conflicts_recomputed_after_exact_seat_overrides_a_global_workbench(directory):
    d=directory;other_wb='other-workbench'
    global_book(d,[account()],980,5)
    global_book(d,[account(wb=other_wb)],981,5,wb=other_wb)
    assert all(r['state']=='conflict' for r in rows(d.catalog()).values())
    assert push(d,[],995,1)
    merged=rows(seats.catalog(d,SITE))
    assert set(merged)=={(other_wb,UID)} and merged[(other_wb,UID)]['available']
    assert all(r['state']=='conflict' for r in rows(d.catalog()).values())


def test_equal_stamps_cannot_promote_a_disputed_holder_or_a_missing_account(directory):
    d=directory;global_book(d,[account(claim={'state':'free','generation':1}),account(OTHER,slot='slot2')],995,1)
    assert push(d,[account(claim={'state':'occupied','consumer_id':'other','holder_id':'A','generation':2})],995,42)
    merged=rows(seats.catalog(d,SITE))
    assert set(merged)=={(WB,UID)} and not merged[(WB,UID)]['available'] and merged[(WB,UID)]['state']=='conflict'


def test_staleness_uses_capture_time_not_the_time_the_seat_received_it(directory):
    d=directory
    assert push(d,[account()],920,51)
    a=rows(seats.catalog(d,SITE))[(WB,UID)]
    assert a['state']=='offline' and a['stale'] and not a['available'] and a['capabilities']==[]


def test_concurrent_callers_share_one_pending_nonce_without_cross_holder_substitution(directory):
    d=directory
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        nonces=list(pool.map(lambda _:seats.request(d,SITE,OWNER,WB,UID,1000)['request_id'],range(16)))
    assert len(set(nonces))==1
    other=seats.request(d,SITE,'另一用户',WB,UID,1000)
    assert other['request_id']!=nonces[0]
    assert not seats.accept(d,SITE,OWNER,WB,UID,payload(other,[account()],995,1))


def test_contacts_reuse_global_friend_evidence_for_a_seat_only_account(directory):
    d=directory;assert push(d,[account()],999,1)
    message={'kind':'contacts','owner_user_id':d.keys.owner_id,'workbench_id':WB,'account_uid':UID,
             'payload':{'contract':CONTRACT,'op':'friends','revision':17,'updated_at':998,'contacts':[{'peer_id':'qa-peer'}]}}
    d.put(message)
    with pytest.raises(ValueError):d.contacts(WB,UID,OWNER)
    result=seats.contacts(d,SITE,OWNER,WB,UID)
    assert result['available'] and not result['stale'] and result['updated_at']==999
    assert result['identity']=={'owner_user_id':OWNER,'workbench_id':WB,'account_uid':UID}
    assert result['contacts']==[{'peer_id':'qa-peer'}] and result['friends_updated_at']==998
    with pytest.raises(ValueError):seats.contacts(d,'another-consumer',OWNER,WB,UID)


def test_front_open_supersedes_background_nonce_and_requires_its_exact_private_reply(directory):
    d=directory
    global_book(d,[account()],999,55)
    # A shared global row and an already validated seat snapshot are insufficient for a new open.
    assert push(d,[account()],999,1)
    old=seats.request(d,SITE,OWNER,WB,UID,1000,force=True)
    front=seats.open_request(d,SITE,OWNER,WB,UID,1000)
    assert front['request_id']!=old['request_id']
    assert front==seats.open_request(d,SITE,OWNER,WB,UID,1002)
    assert front==seats.request(d,SITE,OWNER,WB,UID,1003,force=True)
    assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])
    assert not seats.accept(d,SITE,OWNER,WB,UID,payload(old,[account()],1000,2))
    assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])
    assert seats.accept(d,SITE,OWNER,WB,UID,payload(front,[account()],1000,3))
    assert seats.request(d,SITE,OWNER,WB,UID,1004,force=True) is None
    assert seats.open_request(d,SITE,OWNER,WB,UID,1004)==front
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        finished=list(pool.map(lambda _:seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id']),range(9)))
    assert finished.count(True)==1
    next_round=seats.open_request(d,SITE,OWNER,WB,UID,1005)
    assert next_round['request_id']!=front['request_id']
    assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])


def test_expired_front_and_wrong_consumer_cannot_complete_next_open(directory):
    d=directory;clock=[1000.];d.clock=lambda:clock[0]
    front=seats.open_request(d,SITE,OWNER,WB,UID,clock[0])
    # Old or future data cannot prove a user-visible fresh result even with the right nonce.
    for stamp in (920,1010):
        assert not seats.accept(d,SITE,OWNER,WB,UID,payload(front,[],stamp,4))
        assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])
    clock[0]+=60
    assert not seats.accept(d,SITE,OWNER,WB,UID,payload(front,[account()],1060,5))
    current=seats.open_request(d,SITE,OWNER,WB,UID,clock[0])
    assert current['request_id']!=front['request_id']
    assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])
    assert seats.accept(d,SITE,OWNER,WB,UID,payload(current,[],1060,6))
    assert not seats.finish_open(d,'other-site',OWNER,WB,UID,current['request_id'])
    assert not seats.finish_open(d,SITE,'其他用户',WB,UID,current['request_id'])
    assert seats.finish_open(d,SITE,OWNER,WB,UID,current['request_id'])


def test_background_does_not_pin_expired_foreground_nonce(directory):
    d=directory;front=seats.open_request(d,SITE,OWNER,WB,UID,1000)
    assert seats.request(d,SITE,OWNER,WB,UID,1059)==front
    background=seats.request(d,SITE,OWNER,WB,UID,1060)
    assert background['request_id']!=front['request_id']
    assert seats.request(d,SITE,OWNER,WB,UID,1061)==background


def test_foreground_restarts_if_the_matching_answer_ages_out_before_display(directory):
    d=directory;clock=[1000.];d.clock=lambda:clock[0]
    front=seats.open_request(d,SITE,OWNER,WB,UID,clock[0])
    assert seats.accept(d,SITE,OWNER,WB,UID,payload(front,[account()],941,1))
    clock[0]+=2
    assert not seats.finish_open(d,SITE,OWNER,WB,UID,front['request_id'])
    assert seats.open_request(d,SITE,OWNER,WB,UID,clock[0])['request_id']!=front['request_id']
