"""Actual standalone HTTP action plus real flock; no installer or gateway I/O."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import fcntl
import json
import os

import pytest
from fastapi.testclient import TestClient

from tests.acceptance.test_remote_upgrade_20261030 import (
    installation,signing,job,private_file,DownloadGateway,worker_gateway,
)
from deploy.upgrade_daemon import create_app
from deploy import remote_upgrade as worker,upgrade_supervisor as supervisor
from server.auth import AuthConfig,AuthService,AuthUser
from server.upgrade_control import UpgradeControl


@pytest.fixture
def recovery_action(installation,monkeypatch, tmp_path):
    identity=job(installation,'unknown',code='UPGRADE_ROLLBACK_FAILED')
    installation.store.set('recovery:'+identity,{'attempts':3,'state':'pending','original_code':'HEALTH_UNAVAILABLE'})
    stage=installation.store.root/'jobs'/identity
    private_file(stage/'baseline.json',json.dumps(installation.baseline))
    auth=AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-session-secret-at-least-32', state_dir=str(tmp_path / "state"))
    env=installation.prefix/'config/xunjia.env'
    private_file(env,env.read_text()+'XUNJIA_SSO_SECRET=synthetic-sso\nXUNJIA_AUTH_SECRET=synthetic-session-secret-at-least-32\n')
    token=AuthService(auth).issue_token(AuthUser('operator','Synthetic operator'))
    attempts=[];stops=[];quiet=[True];contended=Event()
    original_flock=fcntl.flock
    def observed_flock(fd,operation):
        try:return original_flock(fd,operation)
        except BlockingIOError:
            if os.readlink('/proc/self/fd/'+str(fd))==str(installation.store.root/'operation.lock'):
                contended.set()
            raise
    monkeypatch.setattr(fcntl,'flock',observed_flock)
    monkeypatch.setattr(supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'not-found'})
    monkeypatch.setattr(supervisor,'unit_quiescent',lambda *args:quiet[0])
    monkeypatch.setattr(worker,'stop_installer',lambda *args:stops.append(args))
    def recovered(*args,on_admitted=None):
        if on_admitted is not None:on_admitted()
        attempts.append(args)
        return {'rollback':'restored','health':'ready','previous_build':installation.baseline['build_id']}
    monkeypatch.setattr(worker,'recover_job',recovered)
    gateway=DownloadGateway(b'never-redownload');worker_gateway(monkeypatch,gateway)
    with TestClient(create_app(installation.prefix,background=False)) as client:
        client.headers.update({'Authorization':'Bearer '+token})
        yield installation,identity,client,attempts,stops,quiet,contended,gateway


def verify_one_manual_attempt(case):
    installation,identity,client,attempts,stops,quiet,contended,gateway=case
    assert len(attempts)==len(stops)==1
    assert installation.store.latest()['id']==identity
    assert installation.store.latest()['state']=='failed'
    record=installation.store.get('recovery:'+identity)
    assert record['attempts']==4 and record['state']=='complete'
    assert gateway.downloads==0
    with installation.store.db() as db:assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0]==1


def test_explicit_http_recovery_reports_persistent_lock_busy_then_same_job_retry(recovery_action):
    case=recovery_action;installation,identity,client,attempts,stops,quiet,contended,gateway=case
    baseline=(installation.store.root/'jobs'/identity/'baseline.json').read_bytes()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with installation.store.lock():
            request=pool.submit(client.post,'/api/system/upgrade/'+identity+'/recover',json={})
            response=request.result(timeout=6)
            assert contended.is_set(), 'A real operation.lock collision must occur'
            assert response.status_code==409, response.text
            assert response.json().get('ok') is not True and 'UPGRADE_RECOVERY_BUSY' in response.text
            assert response.json()['code']=='UPGRADE_RECOVERY_BUSY'
            assert response.headers['Retry-After']=='2'
            assert not attempts and not stops
            assert installation.store.get('recovery:'+identity)['attempts']==3
    for _ in range(2):UpgradeControl(installation.prefix).resume()
    assert not attempts, 'A busy manual action cannot reopen exhausted automatic attempts'
    response=client.post('/api/system/upgrade/'+identity+'/recover',json={})
    assert response.status_code==202 and response.json()['ok'] is True
    assert not attempts and not stops
    assert installation.store.get('recovery:'+identity)['attempts']==3
    assert installation.store.get('recovery:'+identity)['manual_request']['state']=='pending'
    UpgradeControl(installation.prefix).resume()
    verify_one_manual_attempt(case)
    assert (installation.store.root/'jobs'/identity/'baseline.json').read_bytes()==baseline


def test_explicit_http_recovery_waits_for_short_lock_and_executes_once(recovery_action):
    case=recovery_action;installation,identity,client,attempts,stops,quiet,contended,gateway=case
    held,release=Event(),Event()
    def holder():
        with installation.store.lock():
            held.set();assert release.wait(5)
    with ThreadPoolExecutor(max_workers=2) as pool:
        blocker=pool.submit(holder);assert held.wait(3)
        request=pool.submit(client.post,'/api/system/upgrade/'+identity+'/recover',json={})
        try:assert contended.wait(3), 'The request must encounter the independent holder'
        finally:release.set()
        blocker.result(timeout=3)
        response=request.result(timeout=6)
    assert response.status_code==202 and response.json()['ok'] is True,response.text
    assert not attempts and not stops
    assert installation.store.get('recovery:'+identity)['attempts']==3
    assert installation.store.get('recovery:'+identity)['manual_request']['state']=='pending'
    UpgradeControl(installation.prefix).resume()
    verify_one_manual_attempt(case)


def test_explicit_http_recovery_cannot_report_success_while_worker_is_not_quiet(recovery_action):
    case=recovery_action;installation,identity,client,attempts,stops,quiet,contended,gateway=case
    quiet[0]=False
    response=client.post('/api/system/upgrade/'+identity+'/recover',json={})
    assert response.status_code==409 and response.json().get('ok') is not True,response.text
    assert 'UPGRADE_RECOVERY_BUSY' in response.text
    assert not attempts and not stops and installation.store.get('recovery:'+identity)['attempts']==3
    assert gateway.downloads==0


@pytest.mark.parametrize('change',['operator','job'])
def test_waiting_manual_recovery_rechecks_operator_and_job_under_lock(recovery_action,change):
    installation,identity,client,attempts,stops,quiet,contended,gateway=recovery_action
    with ThreadPoolExecutor(max_workers=1) as pool:
        with installation.store.lock():
            request=pool.submit(client.post,'/api/system/upgrade/'+identity+'/recover',json={})
            assert contended.wait(3)
            if change=='operator':
                updated={**installation.config,'operators':['another-operator']}
                private_file(installation.prefix/'config/upgrade-channel.json',json.dumps(updated))
            else:
                with installation.store.db() as db:
                    old=db.execute('SELECT created_at FROM job WHERE id=?',(identity,)).fetchone()[0]
                    db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                        ('f'*32,'unknown','operator',old+1,old+1,'UPGRADE_ROLLBACK_FAILED'))
        response=request.result(timeout=6)
    assert response.status_code==(403 if change=='operator' else 409),response.text
    assert response.json().get('ok') is not True
    if change=='job':assert 'UPGRADE_RECOVERY_JOB_CHANGED' in response.text
    assert not attempts and not stops and gateway.downloads==0
    assert installation.store.get('recovery:'+identity)['attempts']==3


def test_two_concurrent_http_recovery_actions_cannot_execute_the_same_job_twice(recovery_action,monkeypatch):
    case=recovery_action;installation,identity,client,attempts,stops,quiet,contended,gateway=case
    entered,release=Event(),Event()
    def held_recovery(*args,on_admitted=None):
        if on_admitted is not None:on_admitted()
        attempts.append(args);entered.set()
        assert release.wait(5)
        return {'rollback':'restored','health':'ready','previous_build':installation.baseline['build_id']}
    monkeypatch.setattr(worker,'recover_job',held_recovery)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(client.post,'/api/system/upgrade/'+identity+'/recover',json={})
        second=pool.submit(client.post,'/api/system/upgrade/'+identity+'/recover',json={})
        first_response=first.result(timeout=6);second_response=second.result(timeout=6)
        assert first_response.status_code==second_response.status_code==202
        assert first_response.json()['ok'] is second_response.json()['ok'] is True
        assert not attempts and not stops
        assert installation.store.get('recovery:'+identity)['attempts']==3
        running=pool.submit(UpgradeControl(installation.prefix).resume)
        try:
            assert entered.wait(3)
            response=client.post('/api/system/upgrade/'+identity+'/recover',json={})
            assert response.status_code==409 and response.json()['code']=='UPGRADE_RECOVERY_BUSY'
            assert len(attempts)==len(stops)==1
        finally:release.set();running.result(timeout=6)
    verify_one_manual_attempt(case)
