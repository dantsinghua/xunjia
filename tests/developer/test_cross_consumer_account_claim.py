"""Normal account selection across two isolated business services and one physical collector."""
from tests.cross_consumer_claim_support import (
    OWNER,QD11,QD22,WB,claim_bench,competing_selects,insert_unknown_with_similar_inbound,prior_evidence,
)


def test_catalog_hides_another_consumers_account_even_for_the_same_login(claim_bench):
    a,b,bench=claim_bench
    assert a.catalog()=={} and b.catalog()=={}, 'neither consumer has received a fresh xc answer'
    bench.drain()
    assert set(a.catalog())==set(b.catalog())=={QD11,QD22}
    assert a.select(QD11).is_success
    assert not a.ready(QD11)
    bench.settle([a,b])
    assert a.ready(QD11) and not b.ready(QD11)
    assert set(a.catalog())=={QD11} and b.catalog()=={}, 'only the already-held choice is visible while opening'
    bench.drain()
    assert set(a.catalog())=={QD11,QD22} and set(b.catalog())=={QD22}
    assert b.select(QD11).status_code==409
    assert b.repo.binding_for(OWNER) is None and not bench.wire.business_reads(b.name,QD11)
    assert b.select(QD22).is_success
    bench.settle([a,b])
    assert a.ready(QD11) and b.ready(QD22)
    assert set(a.catalog())=={QD11} and set(b.catalog())=={QD22}
    owners={uid:(p['consumer_id'],p['holder_id']) for uid,_,p in bench.results if p['status']=='granted'}
    assert owners[QD11][0]!=owners[QD22][0] and owners[QD11][1]==owners[QD22][1]==OWNER


def test_concurrent_claims_converge_without_the_loser_reading_business_uplink(claim_bench):
    a,b,bench=claim_bench
    assert all(response.is_success for response in competing_selects(a,b))
    assert not a.ready(QD11) and not b.ready(QD11)
    assert not bench.wire.business_reads(a.name,QD11) and not bench.wire.business_reads(b.name,QD11)
    bench.settle([a,b])
    winners=[site for site in (a,b) if site.ready(QD11)]
    assert len(winners)==1
    winner=winners[0];loser=b if winner is a else a
    assert QD11 in winner.catalog() and QD11 not in loser.catalog()
    assert not bench.wire.business_reads(loser.name,QD11)
    assert any(p['status']=='granted' for _,_,p in bench.results)
    assert any(p['status']=='conflict' for _,_,p in bench.results)
    assert not bench.business


def test_restart_preserves_holder_and_old_unknown_does_not_block_reselection(claim_bench):
    a,b,bench=claim_bench
    assert a.select(QD11).is_success
    bench.settle([a,b]);assert a.ready(QD11)
    insert_unknown_with_similar_inbound(a,QD11)
    before=prior_evidence(a);holder=bench.holder(QD11);binding=a.repo.binding_for(OWNER)
    a.restart();b.restart()
    bench=bench.reboot(a)
    assert bench.holder(QD11)==holder
    for site in (a,b):bench.heartbeat(site)
    assert QD11 in a.catalog() and QD11 not in b.catalog()
    assert a.select(QD11).is_success
    bench.settle([a,b])
    assert a.ready(QD11) and not b.ready(QD11) and holder==bench.holder(QD11)
    assert a.repo.binding_for(OWNER)['version']==binding['version']
    assert prior_evidence(a)==before and before[0]['native_id'] is None and before[0]['state']=='UNKNOWN'
    assert not bench.business


def test_pending_or_losing_service_never_reaches_native_send(claim_bench):
    from tests.cross_consumer_claim_support import send_probe
    a,b,bench=claim_bench
    assert a.select(QD11).is_success
    send_probe(a,QD11,'not-yet')
    assert b.select(QD11).is_success
    send_probe(b,QD11,'also-not-ready')
    bench.settle([a,b])
    winner,loser=(a,b) if a.ready(QD11) else (b,a)
    assert winner.ready(QD11) and not loser.ready(QD11)
    send_probe(loser,QD11,'lost-race')
    bench.drain()
    assert not bench.business and not bench.native_calls
    send_probe(winner,QD11,'native-positive-control')
    bench.drain()
    assert [e[2] for e in bench.business if e[1]=='command']==['native-positive-control']
    assert bench.native_calls==['native-positive-control']


def test_retained_owner_renews_on_normal_select_with_a_newer_physical_context(claim_bench):
    from tests.cross_consumer_claim_support import seed_existing_binding
    a,b,bench=claim_bench
    old_version=int(bench.clock()*1_000_000)-5_000_000
    bench.receivers[QD11].activate_context('test-source-previously-held',old_version+4)
    seed_existing_binding(a,QD11,'retained-service-context',old_version)
    insert_unknown_with_similar_inbound(a,QD11);record=prior_evidence(a)
    consumer=a.site['runtime'].claims.consumer_id(OWNER)
    bench.approve_adoption(QD11,consumer,OWNER,'retained-service-context',old_version)
    bench.heartbeat(a);bench.heartbeat(b)
    assert QD11 in a.catalog() and QD11 not in b.catalog()
    assert a.select(QD11).is_success
    bench.settle([a,b],rounds=5)
    assert a.ready(QD11) and not b.ready(QD11)
    p=a.repo.preferences(OWNER)
    assert p['context_id']=='retained-service-context' and p['context_version']>old_version+4
    assert not p.get('relay_key_confirmation_pending') and bench.physical(QD11)==(p['context_id'],p['context_version'])
    assert prior_evidence(a)==record and not bench.business and not bench.native_calls
    grants=[r for uid,_,r in bench.results if uid==QD11 and r['status']=='granted']
    assert grants and grants[-1]['renewal_challenge']


def test_old_collector_without_claim_support_cannot_register_new_consumers(claim_bench):
    a,b,bench=claim_bench
    bench.legacy_no_claim=True
    for site in (a,b):
        bench.heartbeat(site)
        response=site.select(QD11)
        assert response.status_code in (400,409)
        assert not site.ready(QD11)
        assert site.repo.binding_for(OWNER) is None
    assert not bench.native_calls


def test_delayed_grant_and_old_ready_cannot_satisfy_rotated_request(claim_bench):
    from tests.cross_consumer_claim_support import send_probe
    a,b,bench=claim_bench
    assert a.select(QD11).is_success
    bench.drain()
    first=next(p for uid,_,p in bench.results if uid==QD11 and p['status']=='granted')
    old_route=bench.result_route(QD11,first['consumer_id'])
    assert bench.wire.queues[old_route], 'old signed result must still be in flight'
    rt=a.site['runtime']
    # Simulate the real renewal transaction committed before the service comes back from a restart.
    with a.repo.db.transaction() as tx:
        rt._rotate_wire_epoch(tx,'c'*32,rt._credential_tags(rt.config,rt.keys))
    a.restart()
    bench.heartbeat(a)
    assert a.select(QD11).is_success
    a.tick()
    assert not a.ready(QD11)
    assert a.repo.preferences(OWNER).get('relay_key_confirmation_pending') is True
    send_probe(a,QD11,'forbidden-after-old-proof')
    assert not bench.native_calls
    bench.settle([a,b],rounds=5)
    grants=[p for uid,_,p in bench.results if uid==QD11 and p['status']=='granted']
    assert grants[-1]['request_id']!=first['request_id']
    assert grants[-1]['renewal_challenge']!=first['renewal_challenge']
    assert a.ready(QD11) and not a.repo.preferences(OWNER).get('relay_key_confirmation_pending')
    assert not bench.native_calls and not [r for r in bench.business if r[1]=='command']


def test_private_directory_refresh_converges_without_consuming_new_shared_heartbeats(claim_bench):
    """A gets every later shared heartbeat; B must learn via its authenticated private reply."""
    a,b,bench=claim_bench
    assert b.catalog()=={}
    bench.drain()
    assert set(b.catalog())=={QD11,QD22}
    assert a.select(QD11).is_success
    for _ in range(3):
        now=max(a.site['clock'][0],b.site['clock'][0])+3
        a.site['clock'][0]=b.site['clock'][0]=bench.wire.now=now
        bench.drain()
        bench.heartbeat(a)
    assert a.ready(QD11)
    assert b.catalog()=={}, 'B still has only the old free snapshot, so a new open cannot offer either slot'
    bench.drain()
    assert set(b.catalog())=={QD22}
    cid=b.site['runtime'].claims.consumer_id(OWNER)
    routes={bench.result_route(uid,cid) for uid in (QD11,QD22)}
    assert any(s==b.name and path in routes and op=='download' for s,path,op in bench.wire.operations)
    assert not bench.wire.business_reads(b.name,QD11)


def test_two_users_of_one_service_can_hold_different_accounts(claim_bench):
    from server.auth import AuthUser
    a,b,bench=claim_bench
    assert a.select(QD11).is_success
    bench.settle([a,b]);assert a.ready(QD11)
    other='synthetic-second-operator'
    client=a.site['api']
    client.headers['Authorization']='Bearer '+a.site['app'].state.auth.issue_token(AuthUser(other,other))
    assert QD11 not in a.catalog()
    assert a.select(QD22,other).is_success
    bench.settle([a,b])
    assert a.ready(QD11) and a.ready(QD22,other)
    assert bench.holder(QD11)[1]==OWNER and bench.holder(QD22)[1]==other


def test_already_ready_single_legacy_holder_keeps_existing_selection(claim_bench):
    from tests.cross_consumer_claim_support import seed_existing_binding
    a,b,bench=claim_bench
    bench.legacy_no_claim=True
    version=int(bench.clock()*1_000_000)-2_000_000
    bench.receivers[QD11].activate_context('existing-legacy',version)
    seed_existing_binding(a,QD11,'existing-legacy',version,renewal=False)
    bench.heartbeat(a);bench.heartbeat(b)
    binding=a.repo.binding_for(OWNER)
    assert a.select(QD11).is_success and a.ready(QD11)
    assert a.repo.binding_for(OWNER)['version']==binding['version']
    assert b.select(QD11).status_code in (400,409) and not b.ready(QD11)
