"""Independent process flock ownership must not block the ASGI event loop."""
import asyncio
from contextlib import contextmanager
import fcntl
import multiprocessing
import os
import threading
from types import SimpleNamespace

import pytest

from server import quote_credentials as credentials
from server.quote_control import QuoteControl
from server import quote_control as control_module
from tests.acceptance.test_fix9_credential_atomicity_20261104 import identity,isolate_child,join_owned
from tests.acceptance.test_fix9_upgrade_fence_20261104 import fenced_site,exclusive


def lock_owner(path,release,report,watchdog):
    isolate_child()
    fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        report.send('held')
        requested=release.wait(watchdog)
    finally:os.close(fd)
    report.send('requested' if requested else 'watchdog');report.close()


@contextmanager
def held_credentials(directory,watchdog):
    context=multiprocessing.get_context('spawn');release=context.Event()
    receive,send=context.Pipe(duplex=False)
    path=credentials.resolve_runtime_directory(directory)/'credentials.lock'
    process=context.Process(target=lock_owner,args=(str(path),release,send,watchdog))
    process.start();send.close()
    outcome=SimpleNamespace(release=release,reason=None)
    try:
        assert receive.poll(5) and receive.recv()=='held'
        yield outcome
    finally:
        release.set();join_owned(process)
        assert process.exitcode==0
        assert receive.poll(1)
        outcome.reason=receive.recv();receive.close()


@pytest.mark.parametrize('after_release',['resume','shutdown'])
def test_external_400ms_lock_does_not_starve_timers_or_leave_late_startup(tmp_path,after_release):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    (tmp_path/'collector-state.json').write_text('{"enabled":true}')
    (tmp_path/'collector-state.json').chmod(0o600)
    async def run():
        started=asyncio.Event();sessions=[]
        async def session(values,update):
            sessions.append(values['account']);update(state='streaming');started.set()
            await asyncio.Event().wait()
        control=QuoteControl(directory=tmp_path,reader=object(),session=session,db_check=lambda:{'ok':True})
        try:
            with held_credentials(tmp_path,.4) as owner:
                await control.startup();await control.startup()
                # This timer must execute while another process still holds the
                # flock. A blocking flock forces the holder's 400ms watchdog.
                await asyncio.sleep(.01)
                assert not sessions, 'No session may read credentials without acquiring the owned lock'
                if after_release=='shutdown': await control.shutdown()
                owner.release.set()
            assert owner.reason=='requested', 'The event loop stalled until the external lock watchdog released it'
            if after_release=='resume':
                await asyncio.wait_for(started.wait(),3)
                assert sessions==['synthetic-old']
            else:
                tick=asyncio.Event();asyncio.get_running_loop().call_soon(tick.set);await tick.wait()
                assert sessions==[] and not control.status('manager')['collector_active']
            assert control.status('manager')['code']!='QUOTE_AUTH_REJECTED'
        finally:await control.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('operation',['status','save','test','start'])
def test_http_busy_response_precedes_external_lock_release_and_same_request_can_retry(tmp_path,operation,monkeypatch):
    # Shared quote connection changes are maintainer-only.
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS','manager')
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.auth import AuthConfig,AuthUser
    directory=tmp_path/'credentials';credentials.save_quote(identity('synthetic-old'),directory)
    calls=[]
    def login(account,password):calls.append(account);return {'cookie':'sid=synthetic-new','sid':'synthetic-new'}
    async def session(values,update):update(state='streaming');await asyncio.Event().wait()
    async def probe(values):return {'ok':True,'wss_open':True}
    control=QuoteControl(directory=directory,reader=object(),login=login,session=session,probe=probe,
                         db_check=lambda:{'ok':True})
    revision=control.status('manager')['revision']
    app=create_app(database_url='sqlite:///'+str(tmp_path/'business.db'),enable_background=False,quote_control=control,
                   auth_config=AuthConfig(sso_secret='synthetic',session_secret='s'*40, state_dir=str(tmp_path / "state")))
    headers={'Authorization':'Bearer '+app.state.auth.issue_token(AuthUser('manager','Synthetic'))}
    method='GET' if operation=='status' else 'PUT' if operation=='save' else 'POST'
    path='/api/im/quote'+('' if operation in ('status','save') else '/'+operation)
    body={'account':'synthetic-old','password':'synthetic-old-password','expected_revision':revision}
    before={p.name:p.read_bytes() for p in directory.glob('*.txt')}
    with TestClient(app) as client:
        assert client.get('/api/health/ready').status_code==200
        with held_credentials(directory,1) as owner:
            response=client.request(method,path,json=body if operation!='status' else None,headers=headers)
            assert response.status_code in (400,409),response.text
            assert response.json()['code']=='QUOTE_CREDENTIAL_BUSY'
            assert 'AUTH_REJECTED' not in response.text
            assert calls==[] and {p.name:p.read_bytes() for p in directory.glob('*.txt')}==before
            assert client.get('/api/health/ready').status_code==200
        assert owner.reason=='requested', 'The HTTP request must not wait indefinitely for the external owner'
        retry=client.request(method,path,json=body if operation!='status' else None,headers=headers)
        assert retry.status_code==200,retry.text
        assert retry.json()['ok'] is True


def test_repeated_shutdown_cancellation_keeps_all_shared_gates_until_recovery_worker_finishes(fenced_site,monkeypatch):
    prefix,directory,_=fenced_site
    entered=threading.Event();release=threading.Event();finished=threading.Event();sessions=[]
    original=control_module.recover_for_deployment
    def recover(*args,**kwargs):
        entered.set()
        try:
            if not release.wait(8):raise AssertionError('Synthetic recovery worker was not released')
            return original(*args,**kwargs)
        finally:finished.set()
    monkeypatch.setattr(control_module,'recover_for_deployment',recover)
    async def run():
        async def session(*args):sessions.append(True);await asyncio.Event().wait()
        control=QuoteControl(directory=directory,reader=object(),session=session,db_check=lambda:{'ok':True})
        stopped=None
        async def turn():
            tick=asyncio.Event();asyncio.get_running_loop().call_soon(tick.set);await tick.wait()
        try:
            await control.startup();assert await asyncio.to_thread(entered.wait,3)
            stopped=asyncio.create_task(control.shutdown());await turn()
            for _ in range(2):stopped.cancel();await turn()
            assert not stopped.done() and not finished.is_set()
            for name in ('state/upgrade/operation.lock','.xunjia-incremental.lock','.xunjia-deploy.lock'):
                with pytest.raises(BlockingIOError):
                    with exclusive(prefix/name):pass
            release.set()
            await asyncio.gather(stopped,return_exceptions=True)
            assert stopped.cancelled() and finished.is_set()
            assert sessions==[] and not control.status('manager')['collector_active']
            for name in ('state/upgrade/operation.lock','.xunjia-incremental.lock','.xunjia-deploy.lock'):
                with exclusive(prefix/name):pass
        finally:
            release.set()
            if stopped is not None:await asyncio.gather(stopped,return_exceptions=True)
            await control.shutdown()
    asyncio.run(run())
