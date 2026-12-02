"""Isolated maintenance guard regressions; no real accounts, network, gateway or native sender."""
import json
import sqlite3
from pathlib import Path
import pytest
from relay.gateway_paths import CONTRACT
from relay.protocol import digest as wire_digest
from server.negotiation.application_store import ApplicationStore
from server import qidian_session_repair as repair

@pytest.fixture
def site(tmp_path):
    case=repair.Case('qidian-handoff-case-v1','operator-synthetic','synthetic-uid','synthetic-wb','old',
                     100,repair.sha('old-ctx'),110,repair.sha('other-ctx'),'old-source','c'*64,'d'*64)
    repo=ApplicationStore('sqlite:///'+str(tmp_path/'site.db'),initialize=True)
    repo.bind_account(case.owner,case.uid,case.workbench)
    repo.save_preferences(case.owner,dict(context_id='old-ctx',context_version=100,relay_contract=CONTRACT,
        relay_wire_epoch='e'*32,relay_institution_id='f'*32,relay_key_confirmation_pending=True,
        context_ready=True,context_peers={'existing':1},contact_note='retained'))
    with repo.write(case.owner) as tx:
        tx.execute('UPDATE xj2_owner SET send_allowed=0 WHERE owner_id=?',(case.owner,))
        tx.execute('INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision) '
                   'VALUES(?,?,?,?,?,?,?)',('thread',case.owner,case.workbench,case.uid,'counterparty',3,2))
        repo.audit(tx,case.owner,'existing_history','fact',{'synthetic':True})
    yield case,repo
    repo.db.close()

def prepare(site,barriers=lambda *_:('c'*64,'d'*64),build='new'):
    case,repo=site
    with repo.db.transaction() as tx:
        return case.prepare(tx,build,barriers,clock=lambda:1234)

def observe(site):
    case,repo=site
    with repo.db.transaction(write=False) as tx:return case.observe(tx,'new')

def test_stage_keeps_owner_history_and_waits_for_collector(site,tmp_path):
    case,repo=site;before=repo.binding_for(case.owner)
    assert prepare(site)=='WAITING_FOR_COLLECTOR'
    assert prepare(site,lambda *_:pytest.fail('duplicate requested another change'))=='WAITING_FOR_COLLECTOR'
    p=repo.preferences(case.owner)
    assert p['context_version']==111 and p['context_id']!='old-ctx' and p['relay_wire_epoch']!='e'*32
    assert p['context_started_at']==1234 and p['context_ready'] is False and p['relay_key_confirmation_pending'] is True
    assert p['contact_note']=='retained' and 'context_peers' not in p
    after=repo.binding_for(case.owner)
    for key in ('workbench_id','account_uid','version'):assert before[key]==after[key]
    with repo.db.transaction(write=False) as tx:
        assert tx.execute('SELECT send_allowed FROM xj2_owner').fetchone()['send_allowed']==0
        assert tx.execute('SELECT count(*) n FROM xj2_thread').fetchone()['n']==1
        assert tx.execute('SELECT count(*) n FROM xj2_audit WHERE kind=?',(repair.AUDIT_KIND,)).fetchone()['n']==1
        assert tx.execute("SELECT count(*) n FROM xj2_audit WHERE kind='existing_history'").fetchone()['n']==1
        assert tx.execute('SELECT count(*) n FROM xj2_command').fetchone()['n']==0
    assert not case.has_accepted_echo(tmp_path,p)

@pytest.mark.parametrize('updated,code',[
    ({'context_id':'different'},'ORIGINAL_RENEWAL_CHANGED'),({'context_version':101},'ORIGINAL_RENEWAL_CHANGED'),
    ({'manual_fence_sync':{'queued':1}},'MANUAL_FENCE_OPEN'),({'relay_key_confirmation_pending':False},'ORIGINAL_RENEWAL_CHANGED'),
    ({'relay_contract':'unexpected'},'BINDING_CONTRACT_UNEXPECTED')])
def test_binding_change_refuses_before_new_generation(site,updated,code):
    case,repo=site;repo.save_preferences(case.owner,updated);before=repo.preferences(case.owner)
    with pytest.raises(repair.Hold,match=code):prepare(site)
    assert repo.preferences(case.owner)==before

@pytest.mark.parametrize('state',['QUEUED','PENDING','UNKNOWN'])
def test_keeps_each_unresolved_result(site,state):
    case,repo=site
    with repo.db.transaction() as tx:
        tx.execute("INSERT INTO xj2_command(command_id,request_id,member_id,group_id,thread_id,state,content_hash,body_json,basis_json,"
                   "result_json,cancel_requested,created_at,expires_at) VALUES ('c','r','m','g','thread',?,'h','{}','{}','{}',0,0,0)",(state,))
    with pytest.raises(repair.Hold,match='UNRESOLVED_BUSINESS_OR_RESET'):prepare(site)
    assert observe(site)['unsettled'][state]==1 and repo.preferences(case.owner)['context_id']=='old-ctx'

def test_operator_send_gate_and_foreign_owner_are_rejected(site):
    case,repo=site
    with repo.db.transaction() as tx:tx.execute('UPDATE xj2_owner SET send_allowed=1')
    with pytest.raises(repair.Hold,match='SEND_GATE_OPEN'):prepare(site)
    with repo.db.transaction() as tx:tx.execute("UPDATE xj2_binding SET owner_id='elsewhere'")
    with pytest.raises(repair.Hold,match='BINDING_OWNER_OR_WORKBENCH_CHANGED'):prepare(site)

def test_preparation_is_atomic_even_if_caller_fails(site):
    case,repo=site
    with pytest.raises(RuntimeError):
        with repo.db.transaction() as tx:
            case.prepare(tx,'new',lambda *_:('c'*64,'d'*64),clock=lambda:1234)
            raise RuntimeError('interrupted before commit')
    assert observe(site)['status']=='NOT_PREPARED' and repo.preferences(case.owner)['context_id']=='old-ctx'

def test_receipt_cannot_borrow_a_later_challenge_or_build(site):
    case,repo=site;prepare(site)
    with pytest.raises(repair.Hold,match='OPERATION_NO_LONGER_CURRENT'):prepare(site,build='other')
    repo.save_preferences(case.owner,{'relay_wire_epoch':'b'*32,'context_ready':True,'relay_key_confirmation_pending':False})
    with pytest.raises(repair.Hold,match='OPERATION_NO_LONGER_CURRENT'):observe(site)

def snapshot(site,tmp_path):
    case,repo=site;p=repo.preferences(case.owner);scope='xunjia:'+wire_digest([case.owner,case.workbench,case.uid])
    name=repair.sha(json.dumps([case.owner,case.workbench,case.uid,p['context_id'],p['relay_wire_epoch']]))+'.db'
    dir=tmp_path/'institution-path-v1'/p['relay_institution_id']/'accounts';dir.mkdir(parents=True)
    path=dir/name
    with sqlite3.connect(path) as db:
        db.executescript('CREATE TABLE fg_identity(scope TEXT);CREATE TABLE tx_outbox(scope TEXT,status TEXT);'
                         'CREATE TABLE fg_upload(scope TEXT,state TEXT);CREATE TABLE fg_download(scope TEXT,state TEXT);'
                         'CREATE TABLE ip_delivery(scope TEXT,acked INTEGER,kind TEXT);CREATE TABLE tx_message(scope TEXT,acked INTEGER,kind TEXT);'
                         'CREATE TABLE tx_publication(scope TEXT,uploaded INTEGER,data TEXT);')
        db.execute('INSERT INTO fg_identity VALUES(?)',(scope,))
    return p,scope,path

@pytest.mark.parametrize('command',[
    "INSERT INTO tx_outbox VALUES(?,'pending')","INSERT INTO fg_upload VALUES(?,'UNKNOWN')",
    "INSERT INTO fg_download VALUES(?,'STORED')","INSERT INTO ip_delivery VALUES(?,0,'command')",
    "INSERT INTO tx_message VALUES(?,0,'receipt')","INSERT INTO tx_publication VALUES(?,0,'{}')"])
def test_unsettled_transport_stops_and_preserves_journal(site,tmp_path,command):
    case,_=site;p,scope,path=snapshot(site,tmp_path)
    case.check_journals(tmp_path,p)
    with sqlite3.connect(path) as db:db.execute(command,(scope,))
    before=path.read_bytes()
    with pytest.raises(repair.Hold,match='SERVICE_TRANSPORT_NEEDS_RECONCILIATION'):case.check_journals(tmp_path,p)
    assert path.read_bytes()==before

def test_uncheckpointed_wal_not_ignored(site,tmp_path):
    case,_=site;p,_,path=snapshot(site,tmp_path)
    Path(str(path)+'-wal').write_bytes(b'pending synthetic WAL')
    with pytest.raises(repair.Hold,match='UNVERIFIED_SQLITE_WAL'):case.check_journals(tmp_path,p)

def test_unregistered_case_and_unverified_or_stale_observation(site,monkeypatch):
    import dataclasses
    case,_=site
    docs={'case.json':b'{}'}
    monkeypatch.setattr(repair,'read_record',lambda _,name:docs[name])
    with pytest.raises(repair.Hold,match='UNREGISTERED_HANDOFF_CASE'):repair.Case.load(Path('.'))
    src=json.dumps(dict(retirement_status='ENFORCED_IN_LOCAL_NORMAL_ENTRY',source_owner=case.source_owner,
                        all_four_historical_command_results_matched=True)).encode()
    case=dataclasses.replace(case,local_retirement_sha256=repair.sha(src))
    live=dict(schema='qidian-handoff-observation-v1',uid=case.uid,workbench=case.workbench,context_sha256=case.physical_context_sha256,
              version=case.physical_version,pid=100,observed_at=100,runtime_wheel_sha256=repair.WHEEL_SHA256,
              host_sync_sha256=repair.HOST_SHA256,challenge_basis='running_full_host_matches_exercised_digest',
              process_source_verified=True,single_live_slot=True,collector_lease_held=True,queued=0,pending=0,unknown=0,
              unresolved_native=0,unresolved_transport=0,unresolved_resets=0)
    docs['retired.json']=src;docs['collector.json']=json.dumps(live).encode()
    assert case.evidence(Path('.'),100)==(repair.sha(src),repair.sha(docs['collector.json']))
    with pytest.raises(repair.Hold,match='DESKTOP_EVIDENCE_EXPIRED'):case.evidence(Path('.'),701)
    for update,code in [({'collector_lease_held':False},'DESKTOP_RUNTIME_NOT_VERIFIED'),({'version':105},'PHYSICAL_CONTEXT_CHANGED'),
                        ({'runtime_wheel_sha256':'0'*64},'DESKTOP_RUNTIME_NOT_VERIFIED'),({'unknown':None},'DESKTOP_UNRESOLVED'),
                        ({'unresolved_resets':1},'DESKTOP_UNRESOLVED')]:
        docs['collector.json']=json.dumps({**live,**update}).encode()
        with pytest.raises(repair.Hold,match=code):case.evidence(Path('.'),100)

@pytest.mark.parametrize('action,service_state,expected',[
    ('check','active','NOT_PREPARED'),('verify','active','NOT_PREPARED'),
    ('prepare','active','SERVICE_STOP_NOT_CONFIRMED'),('prepare','restarted','SERVICE_STOP_NOT_CONFIRMED'),
    ('prepare','stopped','WAITING_FOR_COLLECTOR'),('prepare','upgrade','DEPLOYMENT_CHANGED_OR_OPEN'),
])
def test_site_command_requires_matching_release_and_quiescent_unit(site,tmp_path,monkeypatch,action,service_state,expected):
    import contextlib
    import sys
    from types import SimpleNamespace
    from scripts import repair_qidian_session as cli
    from server import db as db_module
    case,repo=site
    calls=[]
    @contextlib.contextmanager
    def lock():calls.append('lock');yield
    def quiet():
        calls.append('quiet')
        if service_state=='active' or service_state=='restarted' and calls.count('quiet')==3:
            raise repair.Hold('SERVICE_STOP_NOT_CONFIRMED')
    mgr=SimpleNamespace(lock=lock,unfinished=lambda:service_state=='upgrade')
    unit=SimpleNamespace(validate=lambda **kwargs:calls.append('validate'),assert_quiescent=quiet)
    monkeypatch.setitem(sys.modules,'manager',SimpleNamespace(Manager=lambda *_,**kw:mgr,SystemService=lambda *_:unit))
    cfg={'XUNJIA_DATABASE_URL':'mysql://review/xunjia_business','XUNJIA_STATE_DIR':str(tmp_path)}
    monkeypatch.setitem(sys.modules,'common',SimpleNamespace(read_env=lambda _:cfg,effective_env=lambda values,*args:values,
                                                             verify_payload=lambda *_:calls.append('integrity')))
    monkeypatch.setattr(cli.os,'geteuid',lambda:0)
    monkeypatch.setattr(cli,'release',lambda _:('new',{'payload':{}}))
    monkeypatch.setattr(cli,'PREFIX',tmp_path)
    monkeypatch.setattr(cli,'control_barrier',contextlib.nullcontext)
    monkeypatch.setattr(cli.Case,'load',lambda _:case)
    monkeypatch.setattr(cli.Case,'evidence',lambda *_:('c'*64,'d'*64))
    monkeypatch.setattr(cli.Case,'check_journals',lambda *_:calls.append('journals'))
    monkeypatch.setattr(db_module,'Database',lambda _:SimpleNamespace(mysql=True,transaction=repo.db.transaction,close=lambda:None))
    if 'CONFIRMED' in expected or expected=='DEPLOYMENT_CHANGED_OR_OPEN':
        with pytest.raises(repair.Hold,match=expected):cli.run(action)
        assert observe(site)['status']=='NOT_PREPARED'
    else:
        assert cli.run(action)['status']==expected
        if action=='prepare':
            assert calls.count('quiet')==3 and 'journals' in calls and 'integrity' in calls
        else:assert not calls

def test_unresolved_upgrade_control_job_blocks_repair_without_creating_a_new_job(tmp_path,monkeypatch):
    import contextlib
    import sys
    from types import SimpleNamespace
    from scripts import repair_qidian_session as cli
    monkeypatch.setattr(cli,'PREFIX',tmp_path)
    path=tmp_path/'state/upgrade';path.mkdir(parents=True)
    with sqlite3.connect(path/'upgrades.db') as tx:
        tx.executescript("CREATE TABLE job(id TEXT,state TEXT,created_at REAL);CREATE TABLE setting(key TEXT,value TEXT);"
                         "INSERT INTO job VALUES('original','queued',100)")
    monkeypatch.setitem(sys.modules,'sysutil',SimpleNamespace(exclusive_lock=lambda *args,**kw:contextlib.nullcontext()))
    with pytest.raises(repair.Hold,match='DEPLOYMENT_CHANGED_OR_OPEN'):
        with cli.control_barrier():pytest.fail('unresolved job was ignored')
    with sqlite3.connect(path/'upgrades.db') as tx:assert tx.execute('SELECT * FROM job').fetchall()==[('original','queued',100)]

def test_formal_arm_release_lineage_uses_rollback_authority_and_actual_previous(site,tmp_path,monkeypatch):
    from scripts import repair_qidian_session as cli
    case,_=site
    old=tmp_path/'releases/initial';app=tmp_path/'releases/second/app'
    old.mkdir(parents=True);app.mkdir(parents=True)
    (old/'RELEASE.json').write_text(json.dumps({'build_id':'old'}))
    (app.parent/'RELEASE.json').write_text(json.dumps({'build_id':'new','previous':str(old)}))
    version=app/'VERSION.json'
    # The formal full ARM builder records rollback_compatible_builds; the signed ZIP carries base_builds.
    version.write_text(json.dumps({'build_id':'new','rollback_compatible_builds':['old']}))
    (tmp_path/'app').symlink_to(app,target_is_directory=True)
    monkeypatch.setattr(cli,'APP',app);monkeypatch.setattr(cli,'PREFIX',tmp_path)
    assert cli.release(case)[0]=='new'
    (old/'RELEASE.json').write_text(json.dumps({'build_id':'third'}))
    with pytest.raises(repair.Hold,match='UNEXPECTED_PREVIOUS_RELEASE'):cli.release(case)
    version.write_text(json.dumps({'build_id':'new','rollback_compatible_builds':[]}))
    with pytest.raises(repair.Hold,match='UNSUPPORTED_RELEASE_LINEAGE'):cli.release(case)
