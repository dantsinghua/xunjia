"""Context proof, transient directory availability and command outcomes are independent."""
import copy
import pytest
from tests.institution_test_support import build_harness, OWNER
from server.channel_readiness import ChannelAdmission
from server.negotiation.runtime import Dispatcher

WB, UID = 'wb-a', 'account-a'

@pytest.fixture
def ready_site(tmp_path, monkeypatch):
    s=build_harness(tmp_path,monkeypatch)
    try:
        yield s
    finally:
        s['stack'].close()
        s['repository'].db.close()

def admission(s):
    app=s['app']
    return ChannelAdmission(app.state.inquiry,app.state.institution,app.state.transport,True,
        {'workers':{'dispatch':{'running':True},'inbox':{'running':True}}})

def unavailable(s, monkeypatch):
    rt=s['runtime'];original=rt.claims.account
    state={'online':False}
    def account(*args):
        row=original(*args)
        return {**row,'available':False,'stale':True,'state':'offline'} if row and not state['online'] else row
    monkeypatch.setattr(rt.claims,'account',account)
    return state

def rebuild(s):
    rt=s['runtime'];rt.transport.adapters.pop((OWNER,UID,'oss'))
    return rt.install(OWNER,WB,UID)

def test_restore_while_offline_preserves_confirmation_but_blocks_live_send(ready_site,monkeypatch):
    s=ready_site;rt=s['runtime'];before=copy.deepcopy(s['repository'].preferences(OWNER))
    state=unavailable(s,monkeypatch);a=rebuild(s)
    assert before['context_ready'] is True
    assert a.context_ready is True, 'temporary availability must not erase durable handshake'
    assert not a.readiness_guard()
    assert admission(s).report(OWNER)['ready'] is False
    state['online']=True
    assert rt.current_adapter(OWNER) is a
    assert a.readiness_guard() and admission(s).report(OWNER)['code']=='READY'
    assert s['repository'].preferences(OWNER)==before

def test_current_adapter_repairs_old_false_cache_from_matching_persisted_proof(ready_site):
    s=ready_site;rt=s['runtime'];a=rt.current_adapter(OWNER)
    before=copy.deepcopy(s['repository'].preferences(OWNER));a.context_ready=False
    assert rt.current_adapter(OWNER) is a
    assert a.context_ready and admission(s).report(OWNER)['ready']
    assert s['repository'].preferences(OWNER)==before

def test_duplicate_signed_confirmation_repairs_memory_without_replacing_epoch_or_peers(ready_site):
    s=ready_site;rt=s['runtime'];a=rt.current_adapter(OWNER)
    from server import account_claims
    from relay.gateway_paths import CONTRACT
    from relay.protocol import Codec,envelope
    prefs=copy.deepcopy(s['repository'].preferences(OWNER));a.context_ready=False
    payload={'op':'context_ready','contract':CONTRACT,'context_id':a.context_id,
             'context_version':a.context_version,'account_epoch':prefs.get('context_epoch',0)+99,
             'peers':{'untrusted-new-peer':{'min_control_version':123}},
             'renewal_challenge':prefs[account_claims.KEY]['request']['renewal_challenge']}
    binding=s['keys'].binding(WB,UID)
    env=envelope(binding,'manifest',payload,message_id='duplicate-ready',created_at=s['clock'][0],expires_at=s['clock'][0]+120)
    data=a.codec.unpack(Codec(binding,clock=lambda:s['clock'][0]).pack(env))
    rt.accept_manifest(OWNER,a,data)
    assert a.context_ready
    assert s['repository'].preferences(OWNER)==prefs, 'duplicate proof cannot overwrite durable fences'

@pytest.mark.parametrize('change',[{'context_ready':False},{'relay_key_confirmation_pending':True},
    {'claim_release':{'state':'pending'}},{'claim_switch':{'state':'pending'}}])
def test_persisted_revocation_or_renewal_cannot_be_reenabled_by_cache(ready_site,change):
    s=ready_site;rt=s['runtime'];a=rt.current_adapter(OWNER)
    s['repository'].save_preferences(OWNER,change)
    current=rt.current_adapter(OWNER)
    assert current is not None and not current.context_ready
    assert admission(s).report(OWNER)['ready'] is False

def test_missing_initial_confirmation_is_not_fabricated(ready_site,monkeypatch):
    s=ready_site;s['repository'].save_preferences(OWNER,{'context_ready':False})
    state=unavailable(s,monkeypatch);a=rebuild(s);state['online']=True
    assert not s['runtime'].current_adapter(OWNER).context_ready
    assert admission(s).report(OWNER)['code']=='CONTEXT_NOT_READY'

def test_cached_contacts_remain_readable_during_temporary_offline(ready_site,monkeypatch):
    s=ready_site;selector=s['app'].state.collector_selection
    before=selector.contacts(OWNER);assert before['contacts']
    unavailable(s,monkeypatch)
    after=selector.contacts(OWNER)
    assert after['contacts']==before['contacts']
    assert after['friends_updated_at']==before['friends_updated_at']
    with pytest.raises(ValueError):selector.contacts(OWNER,refresh=True)

def test_context_pending_does_not_block_authorized_contact_read_or_sync(ready_site):
    s=ready_site;selector=s['app'].state.collector_selection
    before=selector.contacts(OWNER);s['repository'].save_preferences(OWNER,{'context_ready':False});rebuild(s)
    result=selector.contacts(OWNER,refresh=True)
    assert result['contacts']==before['contacts'] and result['refresh_requested'] is True
    assert admission(s).report(OWNER)['code']=='CONTEXT_NOT_READY'

@pytest.mark.parametrize('status',['UNKNOWN','FAILED','CANCELLED'])
def test_message_outcome_never_changes_context_or_contacts(ready_site,status):
    s=ready_site;svc=s['app'].state.inquiry;repo=s['repository'];commands=svc.commands_core
    value={'code':'SYN-CONTEXT','name':'synthetic','our_side':'BUY','peer_ids':['synthetic-peer'],
        'volume_wan':'100','opening_yield_pct':'2.5','limit_yield_pct':'2.2','step_bp':'2','pricing_basis':'absolute'}
    result=svc.send_direct(OWNER,'first-context-check',[value]);cid=result['commands'][0]['command_id']
    assert commands.claim(OWNER,cid) is not None
    wire=Dispatcher(svc,None)._wire(OWNER,commands.get(OWNER,cid))
    before=copy.deepcopy(repo.preferences(OWNER))
    commands.receipt(OWNER,cid,account_uid=UID,peer_uid=wire['peer_id'],content_hash=wire['content_hash'],status=status,evidence='synthetic-outcome')
    assert repo.preferences(OWNER)==before
    assert admission(s).report(OWNER)['code']=='READY'
    assert s['app'].state.collector_selection.contacts(OWNER)['contacts']
    next_id=svc.manual_send(OWNER,'synthetic-peer','new explicit message','new-context-request')['command_id']
    assert next_id!=cid and commands.claim(OWNER,next_id) is not None
    assert commands.claim(OWNER,cid) is None


def test_real_summary_returns_ready_after_directory_recovery_without_restart(ready_site,monkeypatch):
    s=ready_site;svc=s['app'].state.inquiry;svc.submit_guard=admission(s)
    s['repository'].set_sending(OWNER,True)
    before=copy.deepcopy(s['repository'].preferences(OWNER))
    state=unavailable(s,monkeypatch);a=rebuild(s)
    first=s['api'].get('/api/monitor/summary');assert first.status_code==200
    assert first.json()['data']['sending']['ready'] is False
    state['online']=True
    # Simulate the in-memory false flag left by the installed old code.
    a.context_ready=False
    response=s['api'].get('/api/monitor/summary');assert response.status_code==200
    data=response.json()['data']
    assert data['sending']['ready'] is True and data['sending']['code']=='READY'
    assert data['bot']['status']=='正常'
    assert s['runtime'].current_adapter(OWNER) is a
    assert s['repository'].preferences(OWNER)==before


def test_contacts_are_not_disclosed_after_a_different_consumer_claims_account(ready_site,monkeypatch):
    s=ready_site;rt=s['runtime'];row=rt.claims.account(OWNER,WB,UID)
    assert rt.claims.holds_account(OWNER,WB,UID,s['repository'].preferences(OWNER),row)
    foreign={**row,'claim':{**row['claim'],'consumer_id':'f'*64}}
    monkeypatch.setattr(rt.claims,'account',lambda *args:foreign)
    result=s['app'].state.collector_selection.contacts(OWNER)
    assert result['contacts']==[] and result['friends_updated_at'] is None
    assert not rt.current_adapter(OWNER).readiness_guard()
