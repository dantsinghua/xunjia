"""Synthetic service-side renewal checks; no relay or real credential is used."""
from tests.tls_material import ready_collector
import hashlib
import json
import threading

import pytest

from relay.file_gateway import FileGatewayError
from relay.gateway_paths import CONTRACT
from server import institution_runtime as module
from server.negotiation.application_store import ApplicationStore
from server.transports import TransportRouter


def secret(key='business-a',sm4='synthetic-16-key'):
    return json.dumps({'key':key,'sm4_key':sm4})


@pytest.fixture
def setup_runtime(tmp_path,monkeypatch):
    class Client:
        def __init__(self,config,auth,*,path):
            self.path=path
            self.queue_identity=('https','test.local',443,'',path,hashlib.sha256(auth.key.encode()).hexdigest())
        def pending(self):return 0
        def upload(self,*args):return {'file_key':'synthetic'}
    monkeypatch.setattr(module,'connection_client',Client)
    store=ApplicationStore('sqlite:///'+str(tmp_path/'workspace.db'),initialize=True)
    runtime=module.InstitutionRuntime(store,TransportRouter({}),tmp_path/'connection.json',tmp_path)
    runtime.background_enabled=False
    cert=tmp_path/'cert.pem';cert.write_bytes(b'first')
    runtime.settings_save('admin',{'config_yaml':secret(),'base_url':'https://test.local','client_cert_file':str(cert)})
    for owner in ('a','b'):
        with store.write(owner) as tx:
            prefs=dict(relay_contract=CONTRACT,relay_institution_id=runtime.keys.institution_id,
                       context_id='ctx-'+owner,context_version=11,context_ready=True,context_epoch=2,context_peers={'old':7})
            prefs.update(runtime._credential_tags(runtime.config,runtime.keys))
            tx.execute('INSERT INTO xj2_binding VALUES(?,?,?,?,?,?)',(owner,'uid-'+owner,'wb','oss',4,json.dumps(prefs)))
            tx.execute("INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision) VALUES(?,?,?,?,?,3,3)",
                       ('thread-'+owner,owner,'wb','uid-'+owner,'p'))
            tx.execute("""INSERT INTO xj2_command(command_id,request_id,member_id,group_id,thread_id,state,
                content_hash,body_json,basis_json,result_json,cancel_requested,created_at,expires_at)
                VALUES(?,?,?,?,?,'PENDING','synthetic','{}','{}','{"before":1}',0,1,2)""",
                       ('cmd-'+owner,'req-'+owner,'m-'+owner,'g-'+owner,'thread-'+owner))
    runtime.restore()
    return runtime,store,cert,Client


def save(runtime,**body):
    return runtime.settings_save('admin',{**body,'expected_revision':runtime.applied_revision})


def states(store):
    with store.db.transaction(write=False) as tx:
        return [(r['state'],json.loads(r['result_json'])) for r in tx.execute('SELECT state,result_json FROM xj2_command').fetchall()]


def test_same_path_certificate_renewal_preserves_both_workspaces(setup_runtime):
    runtime,store,cert,_=setup_runtime
    original=runtime.current_adapter('a')
    cert.write_bytes(b'after renewal')
    r=save(runtime)
    assert r['saved'] and not r['reset']
    assert runtime.current_adapter('a') is not original and not original.publication_guard()
    for owner in ('a','b'):
        assert store.binding_for(owner)['version']==4 and runtime.current_adapter(owner).context_ready
    assert states(store)==[('PENDING',{'before':1})]*2
    assert runtime.current_adapter('a').store.path==original.store.path


def test_new_wire_key_preserves_evidence_and_pauses_until_verified(setup_runtime):
    runtime,store,_,_=setup_runtime
    old=runtime.current_adapter('a')
    old_path=old.store.path
    assert not save(runtime,config_yaml=secret(sm4='alternative-key!'))['reset']
    assert all(state=='UNKNOWN' and result['before']==1 and result['wire_renewal_review']
               for state,result in states(store))
    fresh=runtime.current_adapter('a')
    assert old_path.is_file() and fresh.store.path!=old_path
    assert not old.publication_guard() and not fresh.context_ready and fresh.transport_renewal_pending
    payload={'payload':{'op':'context_ready','context_id':'ctx-a','context_version':11,'peers':{},'account_epoch':2}}
    runtime.accept_manifest('a',old,payload)
    assert not fresh.context_ready
    runtime.accept_manifest('a',fresh,payload)
    assert not fresh.context_ready
    payload['payload']['renewal_challenge']=fresh.wire_epoch
    runtime.accept_manifest('a',fresh,payload)
    assert fresh.context_ready and not fresh.transport_renewal_pending
    assert store.preferences('a')['context_peers']=={'old':7}
    assert not runtime.current_adapter('b').context_ready
    restarted=module.InstitutionRuntime(store,TransportRouter({}),runtime.path,runtime.root.parent)
    restarted.restore()
    assert restarted.current_adapter('a').store.path==fresh.store.path
    assert not restarted.current_adapter('b').context_ready
    assert all(state=='UNKNOWN' and result['before']==1 and result['wire_renewal_review']
               for state,result in states(store))


def test_failed_probe_keeps_work_and_does_not_hold_runtime_lock(setup_runtime,monkeypatch,tmp_path):
    runtime,store,_,client=setup_runtime
    orig=runtime.current_adapter('a')
    changed=tmp_path/'renewal.pem';changed.write_bytes(b'new')
    enters=threading.Event();release=threading.Event()
    def pending(self):
        enters.set()
        if not release.wait(4):raise TimeoutError()
        raise FileGatewayError('FILE_GATEWAY_UNAVAILABLE')
    monkeypatch.setattr(client,'pending',pending)
    errors=[]
    def update():
        try:save(runtime,client_cert_file=str(changed))
        except ValueError as e:errors.append(str(e))
    worker=threading.Thread(target=update);worker.start()
    try:
        assert enters.wait(2) and runtime._lock.acquire(timeout=1)
        try:assert runtime.changing and not orig.publication_guard()
        finally:runtime._lock.release()
    finally:release.set();worker.join(4)
    assert errors and not runtime.changing
    assert runtime.current_adapter('a') is orig and orig.publication_guard()
    assert states(store)==[('PENDING',{'before':1})]*2


def test_changed_destination_does_not_reuse_saved_credentials(setup_runtime,monkeypatch):
    runtime,store,_,client=setup_runtime
    def unexpected(self):raise AssertionError('network called')
    monkeypatch.setattr(client,'pending',unexpected)
    for base in ('https://elsewhere.local','https://test.local:8443'):
        with pytest.raises(ValueError,match='须明确提供'):
            save(runtime,base_url=base)
        with pytest.raises(ValueError,match='须明确提供'):
            runtime.settings_test('admin',{'base_url':base})
    assert store.binding_for('a')


def test_business_key_change_retires_both_bindings_without_replay(setup_runtime):
    runtime,store,_,_=setup_runtime
    assert save(runtime,config_yaml=secret(key='another-business'))['reset']
    assert store.binding_for('a') is None and store.binding_for('b') is None
    assert states(store)==[('PENDING',{'before':1})]*2


def test_interrupted_key_rotation_restores_original_binding_and_evidence(setup_runtime,monkeypatch):
    from server.institution_transition import ConfigTransition

    runtime,store,_,_=setup_runtime
    before=runtime.path.read_bytes()
    old_adapter=runtime.current_adapter('a')
    def fail_commit(*_):
        raise OSError('synthetic write failure')
    monkeypatch.setattr(ConfigTransition,'mark_committed',fail_commit)
    with pytest.raises(ValueError,match='原配置与业务未改变'):
        save(runtime,config_yaml=secret(sm4='alternative-key!'))
    assert runtime.path.read_bytes()==before and not runtime.changing
    assert runtime.current_adapter('a') is old_adapter and old_adapter.publication_guard()
    assert states(store)==[('PENDING',{'before':1})]*2
    assert all('relay_wire_epoch' not in store.preferences(owner) for owner in ('a','b'))


def test_old_result_and_unclaimed_new_command_are_not_sent_during_renewal(setup_runtime):
    from types import SimpleNamespace
    from server.negotiation.runtime import Dispatcher

    runtime,store,_,_=setup_runtime
    with store.db.transaction() as tx:
        tx.execute("""INSERT INTO xj2_group(group_id,owner_id,bond_code,our_side,target_volume,trade_day,policy_json,
            boundary_json,valuation_json,version,policy_version,control_version,send_allowed,state,review_needed,handoff_json,plan_json)
            VALUES('g-a','a','x','BUY','1','2026-12-01','{}','{}','{}',1,1,1,1,'OPEN',0,'{}','{}')""")
        tx.execute("""INSERT INTO xj2_command(command_id,request_id,member_id,group_id,thread_id,state,content_hash,
            body_json,basis_json,result_json,cancel_requested,created_at,expires_at)
            VALUES('new','new','member','g-a','thread-a','QUEUED','hash','{}','{}','{}',0,1,9999999999)""")
    save(runtime,config_yaml=secret(sm4='alternative-key!'))
    # No commands API or wire side effects should be reached by either pending path.
    service=SimpleNamespace(repo=store,store=store,commands_core=object())
    dispatcher=Dispatcher(service,runtime.transport)
    assert dispatcher.run_once()==0
    with store.db.transaction(write=False) as tx:
        observed=dict((row['command_id'],row['state']) for row in tx.execute('SELECT command_id,state FROM xj2_command').fetchall())
    assert observed=={'new':'QUEUED','cmd-a':'UNKNOWN','cmd-b':'UNKNOWN'}


def test_signed_renewal_roundtrip_reuses_physical_ledger_and_freezes_old_attempts(setup_runtime,tmp_path,monkeypatch):
    import importlib
    from collections import defaultdict,deque
    import sys
    from pathlib import Path
    from types import ModuleType,SimpleNamespace
    from relay.gateway_paths import account_paths
    from server.receiver_ledger import ReceiverLedger
    from server.institution_transport import InstitutionTransport

    runtime,store,_,client=setup_runtime
    mail=defaultdict(deque)
    def upload(self,name,blob):
        mail[self.path].append(SimpleNamespace(name=name,content=blob))
        return {'file_key':name}
    monkeypatch.setattr(client,'pending',lambda c:len(mail[c.path]))
    monkeypatch.setattr(client,'upload',upload)
    monkeypatch.setattr(client,'download',lambda c:mail[c.path].popleft() if mail[c.path] else None,raising=False)
    # Load the exact Windows candidate handler, with real wire and receiver objects.
    from tests.collector_source_support import collector_module
    host_class = collector_module("ossbox.institution").InstitutionCollectorHost
    collected=[]
    paths=account_paths('wb','uid-a')
    def reopen():
        binding=runtime.keys.binding('wb','uid-a')
        publication=ready_collector(InstitutionTransport(binding,runtime.client(paths['downlink_path']),runtime.client(paths['uplink_path']),
            tmp_path/'publication.sqlite3',role='collector',institution_owner=runtime.keys.owner_id))
        ledger=ReceiverLedger(tmp_path/'receiver.sqlite3',binding)
        host=SimpleNamespace(hosts={('slot','uid-a'):SimpleNamespace(ledger=ledger,bridge=SimpleNamespace(adapters={'oss':publication}))},
            publisher=SimpleNamespace(request_sync=lambda *args:None),
            loop=SimpleNamespace(call_soon_threadsafe=lambda cb:cb()),_contacts_wake=SimpleNamespace(set=lambda:None))
        def receive(data):
            collected.append(dict(data['payload']))
            from server.receiver_ledger import account_lock
            pair,worker=next(iter(host.hosts.items()))
            worker._active=True
            lease=account_lock(tmp_path/"collector-generation",binding,blocking=False)
            host._running=lambda current: host.active and host._lease is current
            with lease:
                host.active=True; host._lease=lease
                try: host_class._sync_request(host,lease,pair,worker,data)
                finally: host.active=False; host._lease=None
        publication.manifest_handler=receive
        return publication,ledger

    first,ledger=reopen()
    old=runtime.current_adapter('a')
    # The old ready packet actually exists in the collector's durable packet cache.
    activation={'contract':CONTRACT,'op':'activate_context','context_id':'ctx-a','context_version':11}
    event={'event_id':'before-rotation','peer_id':'p','direction':'in','text':'synthetic'}
    assert first.store.event(event)['source_seq']==1
    with ledger._db() as db:
        db.execute("INSERT INTO rx_command VALUES(?,?,?,?,'unknown','native-outcome-unproven',0)",
                   (ledger.scope,'unresolved','sealed-identity',json.dumps({'peer_id':'p'})))
        db.execute('INSERT INTO rx_tombstone VALUES(?,?,?,0)',(ledger.scope,'already-seen','immutable'))
    old.publish_manifest(activation)
    first.poll()
    assert collected[-1]==activation
    old.poll()
    with first.store.db() as db:
        db.execute("INSERT INTO fg_upload VALUES(?,?,'UNKNOWN','','evidence')",(first.store.scope,'prior-upload'))
        db.execute('INSERT INTO tx_event_route VALUES(?,?,?,0)',(first.store.scope,event['event_id'],'oss'))

    assert not save(runtime,config_yaml=secret(sm4='alternative-key!'))['reset']
    fresh=runtime.current_adapter('a')
    current,retained=reopen()
    assert first.store.path==current.store.path and retained.scope==ledger.scope
    assert current.store.source_highwater()==1
    with current.store.db() as db:
        assert db.execute("SELECT state,scope FROM fg_upload WHERE id='prior-upload'").fetchone()['scope']!=current.store.scope
        assert not db.execute('SELECT 1 FROM ip_delivery WHERE scope=? AND acked=0',(current.store.scope,)).fetchone()
    with retained._db() as db:
        assert db.execute('SELECT status FROM rx_command WHERE scope=? AND command_id=?',(retained.scope,'unresolved')).fetchone()[0]=='unknown'
        assert db.execute('SELECT fingerprint FROM rx_tombstone WHERE scope=? AND command_id=?',(retained.scope,'already-seen')).fetchone()[0]=='immutable'
    from relay.protocol import ProtocolError
    with pytest.raises(ProtocolError,match='INSTITUTION_WIRE_KEY_CHANGED'):
        first.publish_manifest({'contract':CONTRACT,'op':'sync_contacts'})
    native_state=retained.activate_context(fresh.context_id,fresh.context_version,
                                          published_source_highwater=current.store.source_highwater)
    # Even a valid new-key heartbeat with the correct account and original context
    # cannot finish a renewal without the exact challenge from this transaction.
    current.publish_manifest({'contract':CONTRACT,'op':'context_ready',**native_state,'renewal_challenge':'0'*32})
    fresh.poll()
    assert not fresh.context_ready
    runtime.request_context(fresh)
    # A real in-flight ACK of the old publication can precede the renewal challenge.
    for _ in range(4):
        current.poll()
        fresh.poll()
        if fresh.context_ready:break
    assert fresh.context_ready and not store.preferences('a').get('relay_key_confirmation_pending')
    assert any(q.get('renewal_challenge')==fresh.wire_epoch for q in collected)
    assert current.queue_event(event)==1
    with current.store.db() as db:
        assert db.execute('SELECT uploaded FROM tx_event_route WHERE scope=? AND id=?',(current.store.scope,event['event_id'])).fetchone()[0]==2
    again,_=reopen()
    assert again.store.source_highwater()==1
    assert again.store.event({**event,'event_id':'after-rotation'})['source_seq']==2


def test_external_renewal_reconciles_once_and_survives_restart(setup_runtime):
    runtime,store,_,_=setup_runtime
    other=module.InstitutionRuntime(store,TransportRouter({}),runtime.path,runtime.root.parent)
    other.background_enabled=False
    other.restore()
    assert not save(runtime,config_yaml=secret(sm4='alternative-key!'))['reset']
    epoch=store.preferences('a')['relay_wire_epoch']
    # The other process adopts the committed revision instead of rotating the same bindings again.
    other.settings_save('admin',{'expected_revision':runtime.applied_revision})
    assert store.preferences('a')['relay_wire_epoch']==epoch and other.current_adapter('a').wire_epoch==epoch
    # An externally renewed secret can also replace the protected file at the same path.
    auth_path=runtime.path.parent/runtime.config['auth_file']
    next_auth=auth_path.with_suffix('.next')
    next_auth.write_text(secret(sm4='next-wire-secret'));next_auth.chmod(0o600)
    next_auth.replace(auth_path)
    assert other.current_adapter('a') is None
    with pytest.raises(ValueError,match='凭据已变化'):
        other.settings_test('admin',{})
    save(other)
    assert other.auth.sm4_key==b'next-wire-secret'
    assert store.preferences('a')['relay_wire_epoch']!=epoch
    with store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT count(*) AS n FROM xj2_audit WHERE kind='institution_wire_key_renewed' AND owner_id='a'").fetchone()['n']==2


@pytest.mark.parametrize('proof',[True,False])
def test_binding_without_current_key_tags_requires_a_fresh_challenge(setup_runtime,proof):
    runtime,store,_,_=setup_runtime
    old=runtime.current_adapter('a')
    if proof:
        old.publish_manifest({'contract':CONTRACT,'op':'activate_context','context_id':'ctx-a','context_version':11})
    with store.write('a') as tx:
        prefs=json.loads(tx.execute("SELECT config_json FROM xj2_binding WHERE owner_id='a'").fetchone()['config_json'])
        for k in ('relay_origin','relay_wire_tag'):prefs.pop(k)
        tx.execute("UPDATE xj2_binding SET config_json=? WHERE owner_id='a'",(json.dumps(prefs),))
    changed=module.InstitutionRuntime(store,TransportRouter({}),runtime.path,runtime.root.parent)
    changed.background_enabled=False
    changed.restore()
    adapter=changed.current_adapter('a')
    assert adapter is not None and not adapter.context_ready
    assert adapter.transport_renewal_pending and adapter.wire_epoch
    assert store.binding_for('a')['version']==4
    assert states(store)[0][0]=='UNKNOWN'


@pytest.mark.parametrize('field',['client_cert_file','client_key_file','ca_file'])
def test_external_tls_change_pauses_and_rebuilds_after_verification(setup_runtime,tmp_path,monkeypatch,field):
    runtime,store,cert,client=setup_runtime
    path=cert if field=='client_cert_file' else tmp_path/field
    if path!=cert:
        path.write_bytes(b'original')
        save(runtime,**{field:str(path)})
    previous=runtime.current_adapter('a')
    revision=runtime.applied_revision
    checked=[]
    def pending(c):
        checked.append((runtime.changing,previous.publication_guard()))
        return 0
    monkeypatch.setattr(client,'pending',pending)
    path.unlink()
    assert not runtime._configuration_current() and not previous.publication_guard()
    runtime.tick()
    assert not checked and not runtime.current_adapter('a')
    assert runtime.errors['configuration']=='INSTITUTION_TLS_RENEWAL_PENDING'
    replacement=tmp_path/'new-material'
    replacement.write_bytes(b'new trusted TLS material');replacement.replace(path)
    assert not previous.publication_guard()
    runtime._tls_retry_after=0
    runtime.tick()
    assert checked==[(True,False)]
    fresh=runtime.current_adapter('a')
    assert fresh is not previous and fresh.publication_guard() and not previous.publication_guard()
    assert runtime.applied_revision==revision and store.binding_for('a')['version']==4
    assert states(store)==[('PENDING',{'before':1})]*2


def test_external_tls_failed_auth_does_not_reactivate_old_sender(setup_runtime,tmp_path,monkeypatch):
    runtime,store,cert,client=setup_runtime
    old=runtime.current_adapter('a')
    replacement=tmp_path/'new.pem';replacement.write_bytes(b'changed');replacement.replace(cert)
    def rejected(c):raise FileGatewayError('FILE_GATEWAY_UNAVAILABLE')
    monkeypatch.setattr(client,'pending',rejected)
    runtime.tick()
    assert not old.publication_guard() and runtime.current_adapter('a') is None
    assert store.binding_for('a')['version']==4 and states(store)==[('PENDING',{'before':1})]*2
