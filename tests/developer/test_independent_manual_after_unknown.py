"""A distinct manual send may follow its conversation's UNKNOWN. Native observations stay observations."""
import json
import time

import pytest

from relay.protocol import Binding, Codec, envelope
from server.negotiation.application_store import ApplicationStore
from server.negotiation.prices import LimitPolicy
from server.negotiation.runtime import Dispatcher, Inbox
from server.negotiation.service import Inquiry


OWNER='alice'
UID='300001800'
PEER='310001800'
WB='test-workbench'


@pytest.fixture
def site(tmp_path):
    repo=ApplicationStore('sqlite:///'+str(tmp_path/'business.db'),initialize=True)
    repo.bind_account(OWNER,UID,WB)
    repo.save_preferences(OWNER,{'context_id':'ctx','context_version':10,'context_ready':True,'context_epoch':7})
    service=Inquiry(repo)
    gid=repo.create_group(OWNER,bond_code='100001.IB',our_side='BUY',target_volume='100',
                          trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','2.3'),send_allowed=True)
    repo.add_member(OWNER,gid,account_uid=UID,peer_uid=PEER,workbench_id=WB)
    return repo,service,Binding(OWNER,UID,WB,b's'*32,b'h'*32)


def manual(service,req,text):
    return service.manual_send(OWNER,PEER,text,req)['command_id']


def original(site):
    _,service,_=site;cmd=service.commands_core
    old=manual(service,'original-key','synthetic-original')
    assert cmd.claim(OWNER,old) is not None
    row=cmd.get(OWNER,old)
    wire=Dispatcher(service,None)._wire(OWNER,row)
    return old,wire


def decoded(binding,kind,payload,**extra):
    now=time.time()
    data=envelope(binding,kind,payload,message_id=payload.get('event_id','qa-receipt'),
                  command_id=payload.get('command_id',''),peer_id=PEER,content_hash=payload.get('content_hash',''),
                  control_version=extra.pop('control_version',1),created_at=now,expires_at=now+100)
    data.update(extra)
    codec=Codec(binding)
    return codec.unpack(codec.pack(data))


def unknown(site,wire,evidence):
    _,service,binding=site
    receipt={k:wire[k] for k in ('account_uid','peer_id','command_id','content_hash')}
    receipt.update(status='unknown',evidence=evidence)
    Inbox(service,None).apply(binding,decoded(binding,'receipt',receipt,control_version=wire['control_version']))
    assert service.commands_core.get(OWNER,wire['command_id'])['state']=='UNKNOWN'


@pytest.mark.parametrize('evidence',['transport-uncertain:TimeoutError','qidian-original-action-awaiting-proof'])
def test_distinct_manual_after_generic_unknown_without_replaying_original(site,evidence):
    _,service,_=site;cmd=service.commands_core;old,wire=original(site)
    unknown(site,wire,evidence)
    frozen=cmd.get(OWNER,old)['result_json']
    assert manual(service,'original-key','synthetic-original')==old and cmd.claim(OWNER,old) is None
    nxt=manual(service,'different-key','synthetic-follow-up')
    assert nxt!=old and cmd.claim(OWNER,nxt) is not None
    assert cmd.get(OWNER,nxt)['state']=='PENDING'
    assert cmd.get(OWNER,old)['state']=='UNKNOWN' and cmd.get(OWNER,old)['result_json']==frozen
    assert cmd.claim(OWNER,old) is None and cmd.claim(OWNER,nxt) is None


def test_still_inflight_and_different_account_epochs_remain_barriers(site):
    repo,service,_=site;cmd=service.commands_core;old,wire=original(site)
    nxt=manual(service,'different-key','synthetic-follow-up')
    assert cmd.claim(OWNER,nxt) is None and cmd.get(OWNER,old)['state']=='PENDING'
    unknown(site,wire,'unclassified-unknown')
    # New explicit requests after an account reset have a different durable command epoch.
    repo.save_preferences(OWNER,{'context_epoch':8})
    later=manual(service,'new-epoch','synthetic-after-reset')
    assert cmd.claim(OWNER,later) is None and cmd.get(OWNER,old)['state']=='UNKNOWN'
    with repo.db.transaction(write=False) as tx:
        row=cmd._command(tx,OWNER,later);thread=repo._thread(tx,OWNER,row['thread_id'])
        assert cmd._physical_busy(tx,thread,later,manual=row)
        assert cmd._physical_busy(tx,thread,later)  # No exception for automatic dispatch.


def event(site,key,*,direction,fence=False,sequence=5,occurred=None):
    _,service,binding=site
    payload={'event_id':key,'peer_id':PEER,'direction':direction,'kind':'message','text':'synthetic-original',
             'channel':'qidian','type':'text','native_account_uid':UID,'native_message_id':'native-'+key,
             'ext_msg_id':'native-'+key,'source_seq':sequence,'occurred_at':time.time() if occurred is None else occurred}
    extra={'manual_fence_id':'older-collector-fence','manual_fence_version':4} if fence else {}
    return Inbox(service,None).apply(binding,decoded(binding,'event',payload,**extra))


@pytest.mark.parametrize('legacy_fence',[False,True])
def test_external_outbound_is_chat_and_does_not_adjudicate_pause_or_cancel(site,legacy_fence):
    repo,service,_=site;cmd=service.commands_core
    old,wire=original(site);unknown(site,wire,'outcome-not-known')
    queued=manual(service,'next-key','synthetic-next')
    tid=cmd.get(OWNER,old)['thread_id']
    def gates():
        with repo.db.transaction(write=False) as tx:
            t=repo._thread(tx,OWNER,tid)
            p=tx.execute('SELECT control_version,send_allowed FROM xj2_peer WHERE thread_id=?',(tid,)).fetchone()
            return t['receiver_fence_id'],t['receiver_fence_version'],p['control_version'],p['send_allowed']
    before=gates()
    occurred=time.time()
    event(site,'external-out',direction='out',fence=legacy_fence,occurred=occurred)
    event(site,'external-out',direction='out',fence=legacy_fence,occurred=occurred)
    assert gates()==before
    assert cmd.get(OWNER,old)['state']=='UNKNOWN' and cmd.get(OWNER,queued)['state']=='QUEUED'
    with repo.db.transaction(write=False) as tx:
        stored=tx.execute("SELECT direction,native_id FROM xj2_message WHERE thread_id=? AND event_id=?",(tid,'external-out')).fetchall()
    assert len(stored)==1 and (stored[0]['direction'],stored[0]['native_id'])==('out','native-external-out')
    assert cmd.claim(OWNER,queued) is not None

def test_automatic_quote_stays_queued_when_an_older_manual_outcome_is_unknown(site):
    repo,service,_=site;cmd=service.commands_core;old,wire=original(site)
    unknown(site,wire,'unclassified-unknown')
    # A second open bond in the same physical conversation has no per-member outstanding command.
    gid=repo.create_group(OWNER,bond_code='100003.IB',our_side='BUY',target_volume='100',
                          trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','2.2'),send_allowed=True)
    repo.add_member(OWNER,gid,account_uid=UID,peer_uid=PEER,workbench_id=WB)
    with repo.db.transaction(write=False) as tx:
        member=tx.execute('SELECT member_id FROM xj2_peer WHERE group_id=?',(gid,)).fetchone()['member_id']
    repo.set_sending(OWNER,True);repo.set_sending(OWNER,True,member_id=member)
    with repo.write(OWNER) as tx:basis=cmd._basis(tx,OWNER,member,False)
    proposal={'kind':'REPLY','text':'synthetic-auto'}
    result=cmd.propose(OWNER,member,basis=basis,request_id='automatic',proposal=proposal,
                       validator=lambda data:data,expires_at=time.time()+120)
    assert result['state']=='QUEUED',result.get('error')
    assert cmd.claim(OWNER,result['command_id']) is None
    assert cmd.get(OWNER,result['command_id'])['state']=='QUEUED'
    assert cmd.get(OWNER,old)['state']=='UNKNOWN'


@pytest.mark.parametrize('next_owner,next_wb',[(OWNER,'other-workbench'),('bob',WB)])
def test_unknown_still_blocks_a_different_authorized_workspace(site,next_owner,next_wb):
    from server.fresh_state import clear_workspace
    repo,service,_=site;cmd=service.commands_core;old,wire=original(site)
    unknown(site,wire,'unknown-outcome')
    with repo.write(OWNER) as tx:
        clear_workspace(tx,OWNER,clock=repo.clock)
        tx.execute('DELETE FROM xj2_binding WHERE owner_id=?',(OWNER,))
    repo.bind_account(next_owner,UID,next_wb)
    repo.save_preferences(next_owner,{'context_id':'another-context','context_version':30,'context_ready':True,'context_epoch':7})
    gid=repo.create_group(next_owner,bond_code='100002.IB',our_side='BUY',target_volume='100',
                          trade_day=service.trade_day(),policy=LimitPolicy('ABSOLUTE','2.3'),send_allowed=True)
    repo.add_member(next_owner,gid,account_uid=UID,peer_uid=PEER,workbench_id=next_wb)
    new=service.manual_send(next_owner,PEER,'synthetic new workspace','new-workspace')['command_id']
    assert cmd.claim(next_owner,new) is None
    assert cmd.get(next_owner,new)['state']=='QUEUED' and cmd.get(OWNER,old)['state']=='UNKNOWN'


def test_incoming_watermark_and_explicit_monitor_pause_remain_authoritative(site):
    repo,service,_=site
    with repo.db.transaction(write=False) as tx:
        row=tx.execute('SELECT member_id,thread_id FROM xj2_peer').fetchone()
    tid,mid=row['thread_id'],row['member_id']
    repo.set_sending(OWNER,True,member_id=mid)
    event(site,'external-out-baseline',direction='out',fence=True,sequence=2)
    with repo.db.transaction(write=False) as tx:
        assert repo._member(tx,OWNER,mid)['send_allowed']
        assert repo._thread(tx,OWNER,tid)['source_watermark']==0
    event(site,'incoming-new',direction='in',sequence=19)
    with repo.db.transaction(write=False) as tx:
        assert repo._thread(tx,OWNER,tid)['source_watermark']==19
    # Same store operation invoked by POST /im/inquiry/session/pause.
    repo.set_sending(OWNER,False,member_id=mid)
    with repo.db.transaction(write=False) as tx:
        assert not repo._member(tx,OWNER,mid)['send_allowed']


def test_signed_current_ack_raises_only_its_peers_next_manual_control_versions(site,tmp_path):
    from types import SimpleNamespace as NS
    from relay.file_gateway import GatewayAuth
    from relay.gateway_paths import CONTRACT,InstitutionKeys
    from relay.institution_codec import InstitutionCodec
    from server import account_claims
    from server.institution_claim_channel import ClaimChannel
    from server.institution_runtime import InstitutionRuntime
    from server.receiver_ledger import ReceiverLedger

    repo,service,_=site;cmd=service.commands_core
    repo.save_preferences(OWNER,{'context_epoch':0})
    old,old_wire=original(site);assert old_wire['control_version']<38
    unknown(site,old_wire,'unclassified')
    other_peer='310001801'
    group=cmd.get(OWNER,old)['group_id']
    repo.add_member(OWNER,group,account_uid=UID,peer_uid=other_peer,workbench_id=WB)
    keys=InstitutionKeys.from_auth(GatewayAuth('only-a-test',b'1234567890abcdef'))
    rt=NS(root=tmp_path/'claim-state',keys=keys,repository=repo,errors={})
    rt.claims=ClaimChannel(rt);consumer=rt.claims.consumer_id(OWNER)
    pending,req=account_claims.begin_claim(repo.preferences(OWNER),consumer,OWNER,WB,UID,{'state':'free','generation':0})
    result={**{k:req[k] for k in ('consumer_id','holder_id','request_id','context_id','context_version','renewal_challenge')},
            'op':'account_claim_result','contract':CONTRACT,'status':'granted','generation':1}
    confirmed=account_claims.accept_claim(pending,consumer,OWNER,WB,UID,result)
    repo.save_preferences(OWNER,confirmed)
    directory={'available':True,'claim':{'state':'occupied','holder_id':OWNER,'consumer_id':consumer,'generation':1}}
    rt.claims.account=lambda owner,wb,uid:directory
    physical=keys.binding(WB,UID)
    ledger=ReceiverLedger(tmp_path/'receiver.db',physical)
    with ledger._db() as tx:
        tx.execute('INSERT INTO rx_control(scope,peer_id,min_version) VALUES(?,?,?)',(ledger.scope,PEER,38))
    ack=ledger.activate_context(req['context_id'],req['context_version'],published_source_highwater=0)
    assert ack['peers'][PEER]['min_control_version']==38
    adapter=NS(binding=keys.binding(WB,UID,OWNER),context_id=req['context_id'],context_version=req['context_version'],
               managed_claim=True,context_ready=False)
    def apply_ack(nonce):
        data={'op':'context_ready','contract':CONTRACT,**ack,'renewal_challenge':nonce}
        stamp=time.time()
        outer=envelope(physical,'manifest',data,message_id='qa-control-floor',created_at=stamp,expires_at=stamp+60)
        wire=Codec(physical).pack(outer)
        opened=InstitutionCodec(adapter.binding,keys.owner_id).unpack(wire)
        InstitutionRuntime.accept_manifest(rt,OWNER,adapter,opened)
    apply_ack('f'*32)
    assert not repo.preferences(OWNER)['context_ready'] and not adapter.context_ready
    apply_ack(req['renewal_challenge'])
    assert repo.preferences(OWNER)['context_peers'][PEER]['min_control_version']==38 and adapter.context_ready
    def new_wire(peer,rid):
        cid=service.manual_send(OWNER,peer,'synthetic-'+rid,rid)['command_id']
        assert cmd.claim(OWNER,cid) is not None
        return Dispatcher(service,None)._wire(OWNER,cmd.get(OWNER,cid))
    first=new_wire(PEER,'request-38');unknown(site,first,'unclassified')
    second=new_wire(PEER,'request-39')
    assert (first['control_version'],second['control_version'])==(38,39)
    assert new_wire(other_peer,'other-peer')['control_version']==1
    assert cmd.get(OWNER,old)['state']=='UNKNOWN' and cmd.claim(OWNER,old) is None
