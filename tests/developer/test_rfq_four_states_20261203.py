"""Business lifecycle is not receipt readiness. All data and transports are synthetic."""
import json
from copy import deepcopy
import pytest
from server.negotiation.application_store import status_label
from tests.cutover.test_production_flow import OWNER, desk, draft, confirm, raw
from tests.cutover.test_acceptance_contract import parser, observation

STATES={'待询价','询价中','询价失败','询价完成'}

def group(**changes):
    return {'state':'OPEN','archived':False,'send_allowed':True,**changes}

def peer(**changes):
    return {'send_allowed':True,'command_kind':'INITIAL','command_state':'PENDING',**changes}

@pytest.mark.parametrize('command_state',['QUEUED','PENDING','UNKNOWN','SENT'])
@pytest.mark.parametrize('paused',[False,True])
def test_inquiry_lifecycle_is_not_receipt_or_pause_state(command_state,paused):
    assert status_label(group(send_allowed=not paused),peer(command_state=command_state,send_allowed=not paused))=='询价中'

@pytest.mark.parametrize('command_state',['FAILED','CANCELLED'])
def test_only_failed_initial_is_inquiry_failure(command_state):
    assert status_label(group(),peer(command_state=command_state))=='询价失败'
    assert status_label(group(),peer(command_state=command_state,command_kind='MANUAL'))=='询价中'

@pytest.mark.parametrize('state',['HANDOFF','CLOSED'])
def test_terminal_round_is_inquiry_completed_not_execution_or_trade_state(state):
    assert status_label(group(state=state),peer())=='询价完成'

def test_no_submitted_inquiry_is_waiting_and_group_priority_is_ongoing():
    assert status_label(group(),peer(command_state=None,command_kind=None))=='待询价'
    g=group(peers=[peer(command_state='FAILED'),peer(command_state='UNKNOWN')])
    assert status_label(g)=='询价中'
    assert status_label(group(archived=True),peer())=='询价完成'

def setup_unknown(desk):
    app,c,flows,native,clock=desk
    saved=confirm(c,draft(c));cid=saved['commands'][0]['command_id']
    cmd=app.state.inquiry.commands_core
    claim=cmd.claim(OWNER,cid);assert claim
    wire=app.state.dispatcher._wire(OWNER,claim)
    cmd.receipt(OWNER,cid,account_uid=wire['account_uid'],peer_uid=wire['peer_id'],content_hash=wire['content_hash'],status='UNKNOWN',evidence='synthetic-unconfirmed')
    p=app.state.repository.group_rows(OWNER)[0]['peers'][0]
    return cid,p

def test_parsed_new_inbound_after_unknown_reaches_reply_model_and_dispatches_new_only(desk):
    app,c,flows,native,clock=desk;old,p=setup_unknown(desk)
    cmd=app.state.inquiry.commands_core;original=cmd.get(OWNER,old)
    flows.analyze=parser(lambda snapshot,message:[observation(p,message,segment=message['text'],assertion='QUOTE')])
    raw(app,p['thread_id'],'SYN-A 3.10出500万，还可以谈')
    result=app.state.negotiation_engine.analyze_thread(OWNER,p['thread_id'],force=True)
    assert result['facts_committed'] and not result['rejected'],result
    calls=[]
    def decide(context):
        calls.append(deepcopy(context))
        return {'schema_version':'2.2','action':'WAIT','trader_view':{'reason':'synthetic model received the new quote'}}
    flows.decide=decide
    decision=app.state.negotiation_engine.decide_member(OWNER,p['member_id'])
    assert decision and decision['state']=='WAIT',decision
    assert len(calls)==1 and calls[0]['context'][-1]['direction']=='in'
    assert calls[0]['quotes']['ofr']['price']['value']=='3.10'
    assert cmd.get(OWNER,old)==original and native.sent==[]
    with app.state.repository.write(OWNER) as tx:
        basis=cmd._basis(tx,OWNER,p['member_id'],False)
    proposed=cmd.propose(OWNER,p['member_id'],basis=basis,request_id='independent-new-reply',
        proposal={'kind':'CLARIFY','text':'synthetic follow-up'},validator=lambda value:value,
        expires_at=app.state.repository.clock()+120)
    assert proposed['state']=='QUEUED',proposed
    new=proposed['command_id'];claim=cmd.claim(OWNER,new)
    assert claim and cmd.execution_permission(OWNER,new)
    assert cmd.get(OWNER,old)==original and cmd.claim(OWNER,old) is None
    assert [b['stage'] for b in c.get('/api/monitor/counterparties').json()['data'][0]['bonds']]==['询价中']

def test_no_new_inbound_keeps_automatic_generation_blocked(desk):
    app,c,flows,native,clock=desk;old,p=setup_unknown(desk)
    assert app.state.negotiation_engine.decide_member(OWNER,p['member_id']) is None
    assert not flows.reply_calls and not native.sent


def test_new_parsed_quote_can_produce_and_dispatch_one_new_reply_after_unknown(desk):
    app,c,flows,native,clock=desk;old,p=setup_unknown(desk)
    cmd=app.state.inquiry.commands_core
    flows.analyze=parser(lambda snapshot,message:[observation(p,message,segment=message['text'],assertion='QUOTE')])
    raw(app,p['thread_id'],'SYN-A 3.10出500万，还可以谈')
    result=app.state.negotiation_engine.analyze_thread(OWNER,p['thread_id'],force=True)
    assert result['facts_committed'] and not result['rejected']
    decision=app.state.negotiation_engine.decide_member(OWNER,p['member_id'])
    assert decision and decision['state']=='QUEUED',decision
    new=decision['command_id'];assert new!=old and len(flows.reply_calls)==1
    def still_unknown(wire):
        return {**{k:wire[k] for k in ('command_id','account_uid','peer_id','content_hash')},
            'status':'unknown','evidence':'synthetic-unconfirmed'}
    native.reconcile=native.cancel=still_unknown
    app.state.dispatcher.run_once()
    assert [wire['command_id'] for wire in native.sent]==[new]
    assert cmd.get(OWNER,old)['state']=='UNKNOWN'
    assert cmd.get(OWNER,new)['state']=='SENT'
    assert app.state.negotiation_engine.decide_member(OWNER,p['member_id']) is None

def test_explicit_request_window_is_longer_without_relaxing_automatic_price_lifetime():
    from server.negotiation.settings import Settings
    settings=Settings()
    assert settings.explicit_command_ttl_seconds==300
    assert settings.command_ttl_seconds==120 and settings.pending_grace_seconds==900


@pytest.mark.parametrize('change',['live_pending','receipt_conflict','renewal','other_epoch','historical_only'])
def test_fresh_reply_exception_cannot_bypass_live_or_conflicting_barriers(desk,change):
    app,c,flows,native,clock=desk;old,p=setup_unknown(desk);repo=app.state.repository;cmd=app.state.inquiry.commands_core
    flows.analyze=parser(lambda snapshot,message:[observation(p,message,segment=message['text'],assertion='QUOTE')])
    raw(app,p['thread_id'],'SYN-A 3.10出500万，还可以谈',historical=change=='historical_only')
    app.state.negotiation_engine.analyze_thread(OWNER,p['thread_id'],force=True)
    with repo.write(OWNER) as tx:
        original=cmd._command(tx,OWNER,old);thread=repo._thread(tx,OWNER,p['thread_id']);basis=cmd._basis(tx,OWNER,p['member_id'],True)
        altered=dict(original)
        result=json.loads(original['result_json'])
        if change=='live_pending':altered['state']='PENDING'
        elif change=='receipt_conflict':result['conflict']=True
        elif change=='renewal':result['wire_renewal_review']=True
        elif change=='other_epoch':altered['account_epoch']+=1
        altered['result_json']=json.dumps(result)
        assert not cmd._fresh_inbound_after_unknown(tx,thread,altered,basis)
    assert cmd.get(OWNER,old)['state']=='UNKNOWN' and not native.sent

def test_readable_dify_query_does_not_replace_context_or_leak_internal_controls():
    from server.negotiation.chatflow import stage_query
    context={'bond_code':'SYN-A','boundary':{'value':'2.2'},'context':[{'direction':'in','text':'SYN-A 2.3出500万','historical':False}]}
    before=deepcopy(context);query=stage_query('reply',context)
    assert 'SYN-A' in query and '2.3出500万' in query and '2.2' not in query.replace('2.2版','')
    assert 'context_json' in query and context==before
