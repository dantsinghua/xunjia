"""An operator can recover control evidence without advancing business intake."""
from types import SimpleNamespace
import json
import threading

import pytest

from relay.gateway_paths import CONTRACT
from relay.institution_codec import InstitutionCodec
from relay.protocol import Binding, envelope
from server.institution_runtime import InstitutionRuntime
from server.negotiation.application_store import ApplicationStore
from server.receiver_ledger import ReceiverLedger


@pytest.fixture
def scenario(tmp_path):
    store=ApplicationStore('sqlite:///:memory:',clock=lambda:1000.,initialize=True)
    binding=Binding('user','acct','workbench',b'a'*32,b'b'*32)
    prefs={'context_id':'ctx','context_version':7,'context_epoch':0,'context_ready':True,
           'context_peers':{'peer':{'source_watermark':3}}}
    rejection={'status':'CANCELLED','evidence':'manual-fence-not-observed','native_id':None}
    wire={'command_id':'cmd','owner_user_id':'user','content_hash':'a'*64,'peer_id':'peer','workbench_id':'workbench',
          'context_id':'ctx','account_uid':'acct','account_epoch':0,'kind':'manual_send','receiver_fence_version':1,'receiver_fence_id':'first'}
    result={'wire':wire,'terminal_statuses':['CANCELLED'],'receipts':[rejection]}
    with store.write('user') as tx:
        tx.execute('INSERT INTO xj2_binding VALUES(?,?,?,?,?,?)',('user','acct','workbench','oss',3,json.dumps(prefs)))
        for peer in ('peer','unrelated'):
            tx.execute("INSERT INTO xj2_group VALUES(?,?,?,'BUY','1','2026-11-28','{}','{}','{}',1,1,1,1,'OPEN',0,'{}','{}',0,0)",
                       (peer,'user','SYNTH'))
            tx.execute("INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision,source_watermark,dispatch_version,receiver_fence_id,receiver_fence_version) VALUES(?,'user','workbench','acct',?,5,4,8,9,'first',1)",(peer,peer))
            tx.execute("INSERT INTO xj2_peer(member_id,group_id,thread_id,version,control_version,send_allowed,response_state,our_quote_json) VALUES(?,?,?,1,1,1,'OPEN','{}')",(peer,peer,peer))
        for cid,state in [('cmd','CANCELLED'),('old','QUEUED'),('uncertain','UNKNOWN')]:
            tx.execute('INSERT INTO xj2_command VALUES(?,?,?,?,?,?,?,?,?,?,0,NULL,NULL,0,1500,0)',
                       (cid,cid,'peer','peer','peer',state,'a'*64,'{}','{"binding_version":3}',json.dumps(result)))
    requests=[]
    adapter=SimpleNamespace(binding=binding,context_id='ctx',context_version=7,context_ready=True,publish_manifest=requests.append)
    runtime=InstitutionRuntime.__new__(InstitutionRuntime)
    runtime._lock=threading.RLock();runtime.current_adapter=lambda owner:adapter if owner=='user' else None
    runtime.clock=store.clock;runtime.repository=store;runtime.errors={}
    return store,runtime,adapter,requests


def test_authenticated_handshake_recovers_only_control(scenario,tmp_path):
    store,runtime,adapter,requests=scenario
    assert runtime.recover_manual_fence('user','ctx','cmd')['state']=='requested'
    assert runtime.recover_manual_fence('user','ctx','cmd')['state']=='requested'
    assert len(requests)==1
    request=requests[0]
    assert request['context_id']=='ctx' and request['context_version']>7
    service_codec=InstitutionCodec(adapter.binding,'institution',clock=store.clock)
    wire_binding=service_codec.wire_binding
    ledger=ReceiverLedger(tmp_path/'rx.db',wire_binding,clock=store.clock)
    ledger.activate_context('ctx',7)
    with ledger._db() as db:
        ledger._manual_barrier(db,'peer','native-one')
        ledger._manual_barrier(db,'peer','native-two')
    snap=ledger.activate_context(request['context_id'],request['context_version'])
    event=envelope(wire_binding,'manifest',{'contract':CONTRACT,'op':'context_ready',**snap},
                   message_id='reply',created_at=1000,expires_at=1100)
    verified=service_codec.unpack(service_codec.wire.pack(event))
    runtime.accept_manifest('user',adapter,verified)
    runtime.accept_manifest('user',adapter,verified)
    assert runtime.recover_manual_fence('user','ctx','cmd')['state']=='synchronized'
    with store.db.transaction(write=False) as tx:
        thread=store._thread(tx,'user','peer')
        assert (thread['receiver_fence_version'],thread['receiver_fence_id'])==(2,snap['peers']['peer']['receiver_fence_id'])
        assert (thread['source_watermark'],thread['ingest_revision'],thread['analyzed_revision'],thread['dispatch_version'])==(8,5,4,9)
        assert store._thread(tx,'user','unrelated')['receiver_fence_version']==1
        assert tx.execute("SELECT send_allowed FROM xj2_peer WHERE member_id='unrelated'").fetchone()[0]==1
        assert tx.execute("SELECT send_allowed FROM xj2_peer WHERE member_id='peer'").fetchone()[0]==0
        assert [(r['state'],r['cancel_requested']) for r in tx.execute('SELECT state,cancel_requested FROM xj2_command ORDER BY command_id').fetchall()]==[('CANCELLED',0),('CANCELLED',0),('UNKNOWN',1)]
        assert tx.execute('SELECT COUNT(*) FROM xj2_message').fetchone()[0]==0
    prefs=store.preferences('user')
    assert prefs['context_peers']['peer']['source_watermark']==3 and 'manual_fence_sync' not in prefs


@pytest.mark.parametrize('mismatch',['context','handshake','epoch','peer','equal-conflict','lower'])
def test_unrelated_or_old_proof_cannot_advance(scenario,mismatch):
    store,run,adapter,requests=scenario
    run.recover_manual_fence('user','ctx','cmd')
    snap={**requests[0],'op':'context_ready','account_epoch':0,'peers':{'peer':{'receiver_fence_id':'second','receiver_fence_version':2}}}
    if mismatch=='context':snap['context_id']='other'
    elif mismatch=='handshake':snap['context_version']-=1
    elif mismatch=='epoch':snap['account_epoch']=1
    elif mismatch=='peer':snap['peers']={'other':snap['peers']['peer']}
    elif mismatch=='equal-conflict':snap['peers']['peer']['receiver_fence_version']=1
    else:snap['peers']['peer']={'receiver_fence_id':'','receiver_fence_version':0}
    run.accept_manifest('user',adapter,{'payload':snap})
    with store.db.transaction(write=False) as tx:
        assert store._thread(tx,'user','peer')['receiver_fence_version']==1
    assert 'manual_fence_sync' in store.preferences('user')


def test_request_requires_selected_context_and_matching_native_rejection(scenario):
    store,run,adapter,requests=scenario
    for args in [('user','old','cmd'),('other','ctx','cmd'),('user','ctx','old'),('user','ctx','uncertain')]:
        with pytest.raises(ValueError):run.recover_manual_fence(*args)
    with store.write('user') as tx:
        tx.execute("UPDATE xj2_command SET result_json='{}' WHERE command_id='cmd'")
    with pytest.raises(ValueError):run.recover_manual_fence('user','ctx','cmd')
    assert requests==[] and store.preferences('user')['context_version']==7


def test_restart_timeouts_and_racing_observed_event(scenario):
    store,run,adapter,requests=scenario
    run.recover_manual_fence('user','ctx','cmd')
    first=requests[-1]['context_version']
    with store.write('user') as tx:
        tx.execute("UPDATE xj2_thread SET receiver_fence_id='second',receiver_fence_version=2 WHERE thread_id='peer'")
    assert run.recover_manual_fence('user','ctx','cmd')['state']=='requested'
    # Reloading a persisted request uses the same binding, with a bounded retry window.
    prefs=store.preferences('user')
    restored=SimpleNamespace(binding=adapter.binding,context_id='ctx',context_version=prefs['context_version'],
                             context_ready=True,fence_sync=prefs['manual_fence_sync'],publish_manifest=requests.append)
    run.current_adapter=lambda owner:restored
    store.clock=run.clock=lambda:1062
    run.request_context(restored)
    assert len(requests)==1
    assert run.recover_manual_fence('user','ctx','cmd')['state']=='requested'
    current=requests[-1]['context_version']
    assert current>first
    snap={'op':'context_ready','context_id':'ctx','context_version':first,'account_epoch':0,
          'peers':{'peer':{'receiver_fence_id':'second','receiver_fence_version':2}}}
    run.accept_manifest('user',restored,{'payload':snap})
    assert store.preferences('user').get('manual_fence_sync')
    run.accept_manifest('user',restored,{'payload':{**snap,'context_version':current}})
    assert 'manual_fence_sync' not in store.preferences('user')


def test_higher_cached_peer_proof_never_regresses(scenario):
    store,run,adapter,requests=scenario
    run.recover_manual_fence('user','ctx','cmd')
    with store.write('user') as tx:
        binding=store.require_binding(tx,'user')
        prefs=json.loads(binding['config_json']);prefs['context_peers']['peer'].update(receiver_fence_version=3,receiver_fence_id='third')
        tx.execute("UPDATE xj2_binding SET config_json=? WHERE owner_id='user'",(json.dumps(prefs),))
    snap={**requests[-1],'op':'context_ready','account_epoch':0,'peers':{'peer':{'receiver_fence_id':'second','receiver_fence_version':2}}}
    run.accept_manifest('user',adapter,{'payload':snap})
    assert store.preferences('user')['context_peers']['peer']['receiver_fence_version']==3
    with store.db.transaction(write=False) as tx:
        assert store._thread(tx,'user','peer')['receiver_fence_version']==1


def test_only_explicit_new_manual_request_is_queued_after_recovery(scenario):
    from server.negotiation.service import Inquiry
    store,run,adapter,requests=scenario
    service=Inquiry(store)
    run.recover_manual_fence('user','ctx','cmd')
    with pytest.raises(ValueError,match='MANUAL_FENCE_SYNC_IN_PROGRESS'):
        service.manual_send('user','peer','synthetic check','new-request')
    snap={**requests[-1],'op':'context_ready','account_epoch':0,'peers':{'peer':{'receiver_fence_id':'second','receiver_fence_version':2}}}
    run.accept_manifest('user',adapter,{'payload':snap})
    with store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT COUNT(*) FROM xj2_command WHERE state='QUEUED'").fetchone()[0]==0
    issued=service.manual_send('user','peer','synthetic check','new-request')
    assert issued['status']=='queued' and issued['cmd_id']!='cmd'
    assert service.manual_send('user','peer','synthetic check','new-request')['cmd_id']==issued['cmd_id']
    with store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT COUNT(*) FROM xj2_command WHERE state='QUEUED'").fetchone()[0]==1
        assert tx.execute("SELECT state FROM xj2_command WHERE command_id='cmd'").fetchone()[0]=='CANCELLED'
