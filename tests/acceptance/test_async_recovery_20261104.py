"""Durable HTTP acceptance -> actual recovery/SQLite; no live services or network."""
from concurrent.futures import ThreadPoolExecutor,TimeoutError as FutureTimeout
from threading import Event
from types import SimpleNamespace
import json
import multiprocessing
import os
import fcntl

import pytest
from fastapi.testclient import TestClient

from server import upgrade_diagnostics as diagnostics
from deploy import upgrade_daemon,upgrade_recovery,remote_upgrade as worker,upgrade_supervisor as supervisor
from server.auth import AuthConfig,AuthService,AuthUser
from server.upgrade_control import UpgradeControl,UpgradeStore
from tests.acceptance.test_remote_upgrade_20261030 import signing,private_file
from tests.acceptance.test_upgrade_recovery_20261030 import installed as recovery_site,transaction,JOB
from tests.release.test_deployment_contract import dm


@pytest.fixture
def async_case(recovery_site,signing,monkeypatch, tmp_path):
    case=recovery_site
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    target,journal,txn=transaction(case)
    config={'site_id':'synthetic-bank','queue':'xjup_synthetic','public_key':signing.public.decode(),
            'operators':['operator']}
    private_file(case.prefix/'config/upgrade-channel.json',json.dumps(config))
    # The channel is part of the baseline config; capture it before the attempt.
    baseline['config']=dm.config_fingerprint(case.prefix/'config')
    store=UpgradeStore(case.prefix/'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                   (JOB,'unknown','operator',1,1,'UPGRADE_ROLLBACK_FAILED'))
    store.set('recovery:'+JOB,{'attempts':3,'state':'pending','original_code':'HEALTH_UNAVAILABLE'})
    stage=store.root/'jobs'/JOB;private_file(stage/'baseline.json',json.dumps(baseline))
    quiet=[True];stops=[]
    monkeypatch.setattr(supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'not-found'})
    monkeypatch.setattr(supervisor,'unit_quiescent',lambda *args:quiet[0])
    monkeypatch.setattr(worker,'stop_installer',lambda *args:stops.append(args))
    monkeypatch.setattr(upgrade_daemon,'ROOT',case.prefix/'app')
    from relay import file_gateway_connection
    monkeypatch.setattr(file_gateway_connection,'connection_client',lambda *args,**kw:pytest.fail('Recovery must never download a package'))
    env=dm.read_env(case.prefix/'config/xunjia.env')
    from server.auth import initialize_new_state
    initialize_new_state(case.prefix/'state')
    auth=AuthService(AuthConfig(sso_secret=env['XUNJIA_SSO_SECRET'],session_secret=env['XUNJIA_AUTH_SECRET'], state_dir=str(case.prefix/'state')))
    token=auth.issue_token(AuthUser('operator','Synthetic operator'))
    app=upgrade_daemon.create_app(case.prefix,background=False)
    return SimpleNamespace(site=case,prefix=case.prefix,store=store,stage=stage,baseline=baseline,
        app=app,control=app.state.upgrade_control,headers={'Authorization':'Bearer '+token},quiet=quiet,stops=stops,config=config)


def post(client,case,identity=JOB):
    return client.post('/api/system/upgrade/'+identity+'/recover',json={},headers=case.headers)


def assert_one_complete(case):
    record=case.store.get('recovery:'+JOB)
    assert record['attempts']==4 and record['state']=='complete'
    result=case.store.latest()
    assert result['id']==JOB and (result['state'],result['code'])==('failed','UPGRADE_ROLLBACK_SUCCEEDED')
    assert json.loads(result['result'])=={'phase':'failed','rollback':'restored','health':'ready',
        'previous_build':case.baseline['build_id'],'code':'UPGRADE_WORKER_INTERRUPTED'}
    with case.store.db() as db:assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0]==1


def test_http_acceptance_disconnect_and_real_blocked_background_recovery(async_case):
    case=async_case;entered,release=Event(),Event()
    original_start=case.site.service.start
    def slow_start():
        entered.set()
        assert release.wait(8), 'Test must release the actual service-start recovery boundary'
        original_start()
    case.site.service.start=slow_start
    with ThreadPoolExecutor(max_workers=2) as pool:
        with TestClient(case.app) as client:
            request=pool.submit(post,client,case)
            try:
                try:response=request.result(timeout=.5)
                except FutureTimeout:pytest.fail('Recover POST waited for actual slow recovery instead of durably accepting')
                assert response.status_code==202,response.text
                assert case.store.get('recovery:'+JOB)['attempts']==3
                assert not entered.is_set(), 'HTTP acceptance must not execute the recovery inline'
            finally:
                if not request.done():release.set();request.result(timeout=4)
        # The HTTP client is closed; the existing daemon resume entry owns work.
        running=pool.submit(UpgradeControl(case.prefix).resume)
        try:
            assert entered.wait(3), 'The durable intent must start real recovery without another POST'
            assert case.store.get('recovery:'+JOB)['attempts']==4
            with TestClient(upgrade_daemon.create_app(case.prefix,background=False)) as observer:
                status=observer.get('/api/system/upgrade',headers=case.headers)
                assert status.status_code==200
                assert status.json()['data']['job']['recovery']['state']=='running'
                assert observer.get('/health').status_code==200
                assert status.json()['data']['job']['id']==JOB
                again=post(observer,case)
                assert again.status_code in (202,409),again.text
                assert case.store.get('recovery:'+JOB)['attempts']==4
        finally:release.set();running.result(timeout=5)
    assert_one_complete(case)
    UpgradeControl(case.prefix).resume()
    assert_one_complete(case)


def test_duplicate_pending_posts_share_one_durable_intent_and_one_attempt(async_case):
    case=async_case
    accepted=None
    with TestClient(case.app) as client:
        for _ in range(3):
            response=post(client,case)
            assert response.status_code==202,response.text
            assert response.json()['data']['job']['id']==JOB
            assert case.store.get('recovery:'+JOB)['attempts']==3
            intent=case.store.get('recovery:'+JOB)['manual_request']
            assert intent['state']=='pending' and intent['owner']=='operator'
            if accepted is None:accepted=dict(intent)
            else:assert intent==accepted, 'Duplicate acceptance must reuse the same durable intent'
            assert not case.stops
    UpgradeControl(case.prefix).resume();UpgradeControl(case.prefix).resume()
    assert_one_complete(case)


@pytest.mark.parametrize('fault',['permission','job','worker','config','baseline','pointer'])
def test_accepted_intent_revalidates_before_consuming_attempt_or_acting(async_case,fault):
    case=async_case
    with TestClient(case.app) as client:assert post(client,case).status_code==202
    if fault=='permission':
        private_file(case.prefix/'config/upgrade-channel.json',json.dumps({**case.config,'operators':['someone-else']}))
    elif fault=='job':
        with case.store.db() as db:
            db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                ('f'*32,'unknown','operator',2,2,'UPGRADE_ROLLBACK_FAILED'))
    elif fault=='worker':case.quiet[0]=False
    elif fault=='config':private_file(case.prefix/'config/operator-edit.txt','must not be silently overwritten')
    elif fault=='baseline':(case.stage/'baseline.json').write_text('{ invalid baseline')
    else:
        foreign=case.prefix/'releases/foreign';foreign.mkdir()
        case.site.manager.set_current(foreign)
    current=case.site.manager.current();before=dm.config_fingerprint(case.prefix/'config');case.site.service.calls.clear()
    try:UpgradeControl(case.prefix).resume()
    except (ValueError,PermissionError,dm.DeployError):pass
    assert case.store.get('recovery:'+JOB)['attempts']==3
    assert not {'start','stop'}.intersection(case.site.service.calls)
    assert case.site.manager.current()==current
    assert dm.config_fingerprint(case.prefix/'config')==before
    record=case.store.get('recovery:'+JOB)
    if fault!='worker':
        assert record['manual_request']['state'] not in ('pending','running'), 'Rejected execution must not remain falsely queued'
        assert record['manual_request'].get('code') or record.get('code'), 'A durable refusal needs a visible reason'


def test_automatic_budget_stays_three_and_accepted_manual_intent_adds_only_one(async_case):
    case=async_case
    for _ in range(4):UpgradeControl(case.prefix).resume()
    assert case.store.get('recovery:'+JOB)['attempts']==3 and not case.stops
    with TestClient(case.app) as client:assert post(client,case).status_code==202
    UpgradeControl(case.prefix).resume()
    for _ in range(4):UpgradeControl(case.prefix).resume()
    assert_one_complete(case)


def join_child(child):
    child.join(8)
    if child.is_alive():child.terminate();child.join(3);pytest.fail('Owned synthetic recovery child exceeded its limit')


@pytest.mark.parametrize('window',['accepted-before-claim','claimed-before-action','committed-before-event'])
def test_real_process_exit_does_not_lose_intent_repeat_claim_or_reverse_final_state(async_case,window):
    case=async_case
    if window!='accepted-before-claim':
        with TestClient(case.app) as client:assert post(client,case).status_code==202
    def child_run():
        if window=='accepted-before-claim':
            with TestClient(upgrade_daemon.create_app(case.prefix,background=False)) as client:
                response=post(client,case);assert response.status_code==202,response.text
                assert case.store.get('recovery:'+JOB)['attempts']==3
                os._exit(75)
        if window=='claimed-before-action':
            def before_action(self,txn):
                record=case.store.get('recovery:'+JOB)
                assert record['attempts']==4 and record['manual_request']['state']=='running'
                os._exit(76)
            dm.Manager.restore=before_action
        else:
            event=diagnostics._append_event
            def after_commit(db, entry):
                phase, code = entry["phase"], entry["code"]
                if phase=='failed' and code=='UPGRADE_ROLLBACK_SUCCEEDED':
                    assert_one_complete(case)
                    assert case.store.get('recovery:'+JOB)['manual_request']['state']=='complete'
                    os._exit(77)
                return event(db, entry)
            diagnostics._append_event=after_commit
        UpgradeControl(case.prefix).resume()
    child=multiprocessing.get_context('fork').Process(target=child_run)
    child.start();join_child(child)
    assert child.exitcode=={'accepted-before-claim':75,'claimed-before-action':76,'committed-before-event':77}[window]
    case.site.service.calls.clear()
    for _ in range(3):UpgradeControl(case.prefix).resume()
    record=case.store.get('recovery:'+JOB)
    assert record['attempts']==4
    if window=='claimed-before-action':
        assert case.store.latest()['state']=='unknown'
        assert record['manual_request']['state']!='pending', 'A consumed manual authorization cannot reappear after restart'
        assert not {'start','stop'}.intersection(case.site.service.calls)
    else:assert_one_complete(case)
    with case.store.db() as db:assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0]==1


def test_diagnostic_event_failure_after_terminal_commit_cannot_reverse_recovery(async_case,monkeypatch):
    case=async_case
    with TestClient(case.app) as client:assert post(client,case).status_code==202
    original=diagnostics._append_event;failures=[]
    def fail_event(db, entry):
        phase, code = entry["phase"], entry["code"]
        if phase=='failed' and code=='UPGRADE_ROLLBACK_SUCCEEDED':
            failures.append(code);raise OSError('synthetic event log storage unavailable')
        return original(db, entry)
    monkeypatch.setattr(diagnostics, "_append_event", fail_event)
    try:UpgradeControl(case.prefix).resume()
    except OSError:pass
    assert failures==['UPGRADE_ROLLBACK_SUCCEEDED']
    assert_one_complete(case)


@pytest.mark.parametrize('hold',['short','persistent'])
def test_actual_operation_lock_has_bounded_acceptance_without_consuming_attempt(async_case,monkeypatch,hold):
    case=async_case;entered,release,contended=Event(),Event(),Event()
    original=fcntl.flock
    def observed(fd,operation):
        try:return original(fd,operation)
        except BlockingIOError:
            if os.readlink('/proc/self/fd/'+str(fd))==str(case.store.root/'operation.lock'):contended.set()
            raise
    monkeypatch.setattr(fcntl,'flock',observed)
    def holder():
        with case.store.lock():entered.set();assert release.wait(8)
    with TestClient(case.app) as client,ThreadPoolExecutor(max_workers=2) as pool:
        blocking=pool.submit(holder);assert entered.wait(2)
        requesting=pool.submit(post,client,case)
        try:
            assert contended.wait(2)
            if hold=='short':release.set()
            response=requesting.result(timeout=4)
            assert response.status_code==(202 if hold=='short' else 409),response.text
            if hold=='persistent':
                assert response.json()['code']=='UPGRADE_RECOVERY_BUSY' and response.headers['Retry-After']=='2'
            assert case.store.get('recovery:'+JOB)['attempts']==3 and not case.stops
        finally:release.set();blocking.result(timeout=2)
    if hold=='short':UpgradeControl(case.prefix).resume();assert_one_complete(case)


@pytest.mark.parametrize('denied',['worker','permission','wrong-job'])
def test_unaccepted_recovery_cannot_create_manual_intent_or_attempt(async_case,denied):
    case=async_case
    if denied=='worker':case.quiet[0]=False
    elif denied=='permission':private_file(case.prefix/'config/upgrade-channel.json',json.dumps({**case.config,'operators':['other']}))
    with TestClient(case.app) as client:
        response=post(client,case,'f'*32 if denied=='wrong-job' else JOB)
    assert response.status_code==(403 if denied=='permission' else 409)
    record=case.store.get('recovery:'+JOB)
    assert record['attempts']==3 and not record.get('manual_request') and not case.stops


def test_live_installer_alone_blocks_http_acceptance_before_manual_intent(async_case,monkeypatch):
    case=async_case
    monkeypatch.setattr(supervisor,'unit_quiescent',lambda unit,status:not unit.startswith('xunjia-upgrade-apply-'))
    before=case.store.get('recovery:'+JOB);current=case.site.manager.current()
    with TestClient(case.app) as client:response=post(client,case)
    assert response.status_code==409,response.text
    assert response.json()['code']=='UPGRADE_RECOVERY_BUSY'
    assert case.store.get('recovery:'+JOB)==before
    assert case.store.get('manual_recovery_job') is None
    assert not case.stops and case.site.manager.current()==current
