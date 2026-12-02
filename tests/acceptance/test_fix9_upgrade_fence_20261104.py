"""Real upgrade lock files/SQLite block synthetic collector login and writes."""
import asyncio
from contextlib import contextmanager
import fcntl
import json
import os
import threading

import pytest

from server.quote_control import QuoteControl
from server.quote_credentials import save_quote,snapshot
from server.upgrade_control import UpgradeStore
from tests.acceptance.test_fix9_credential_atomicity_20261104 import identity
from deploy.common import config_fingerprint
from collector.qb_gateway import QuoteAuthenticationError
from tests.acceptance.test_fix9_quotes_20261104 import explicit_auth_rejection


@pytest.fixture
def fenced_site(tmp_path,monkeypatch):
    prefix=tmp_path/'site';directory=prefix/'config/innodealing'
    state=prefix/'state';state.mkdir(parents=True)
    monkeypatch.setenv('XUNJIA_PREFIX',str(prefix))
    monkeypatch.setenv('XUNJIA_STATE_DIR',str(state))
    monkeypatch.setenv('QB_CONFIG_DIR',str(directory))
    save_quote({**identity('synthetic-saved'),'cookie':'','sid':''},directory)
    (directory/'collector-state.json').write_text(json.dumps({'enabled':True}))
    (directory/'collector-state.json').chmod(0o600)
    return prefix,directory,state


@contextmanager
def exclusive(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally: os.close(fd)


def control_for(directory):
    called=[];ready=asyncio.Event()
    def login(account,password):
        called.append(account)
        return {'cookie':'sid=synthetic-fresh','sid':'synthetic-fresh'}
    async def session(values,update):
        update(state='streaming');ready.set();await asyncio.Event().wait()
    async def probe(values): return {'ok':True,'wss_open':True}
    control=QuoteControl(directory=directory,reader=object(),login=login,session=session,probe=probe,
                         db_check=lambda:{'ok':True})
    return control,called,ready


async def observed_upgrade_wait(control):
    # The filesystem guard now runs in a worker thread. A single loop turn is
    # not proof that it observed the lock; wait on its public state with a limit.
    async def observe():
        while control.status('manager')['collector_state']!='waiting_upgrade':
            await asyncio.sleep(.005)
    await asyncio.wait_for(observe(),1)


@pytest.mark.parametrize('lock_name',['state/upgrade/operation.lock','.xunjia-incremental.lock','.xunjia-deploy.lock'])
def test_startup_returns_while_each_upgrade_lock_separately_prevents_login(fenced_site,lock_name):
    prefix,directory,_=fenced_site
    async def run():
        control,called,ready=control_for(directory)
        before=config_fingerprint(prefix/'config')
        try:
            with exclusive(prefix/lock_name):
                await asyncio.wait_for(control.startup(),.5)
                await observed_upgrade_wait(control)
                assert control.status('manager')['collector_state']=='waiting_upgrade'
                assert called==[], 'Startup must defer login while this upgrade owner holds its lock'
                assert config_fingerprint(prefix/'config')==before
                assert not control.status('manager')['collector_active']
            await asyncio.wait_for(ready.wait(),6)
            assert called==['synthetic-saved']
        finally: await control.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('operation',['save','test','start'])
def test_remote_operation_lock_alone_rejects_interactive_credentials_work(fenced_site,operation):
    prefix,directory,_=fenced_site
    async def run():
        control,called,_=control_for(directory)
        revision=control.status('manager')['revision']
        body={'account':'synthetic-saved','password':'synthetic-new','expected_revision':revision}
        before=snapshot(directory)
        try:
            with exclusive(prefix/'state/upgrade/operation.lock'):
                with pytest.raises(ValueError): await getattr(control,operation)('manager',body)
                assert called==[] and snapshot(directory)==before
        finally: await control.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('phase',['installing','unknown','pending-recovery','corrupt-state'])
def test_released_locks_do_not_override_unfinished_or_invalid_durable_upgrade_state(fenced_site,phase):
    prefix,directory,state=fenced_site
    store=UpgradeStore(state/'upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   ('1'*32,'failed' if phase=='pending-recovery' else phase,'synthetic',1,1))
    if phase=='pending-recovery':store.set('recovery:'+'1'*32,{'state':'pending','attempts':0})
    if phase=='corrupt-state':store.path.write_bytes(b'synthetic invalid SQLite')
    async def run():
        control,called,_=control_for(directory)
        before=config_fingerprint(prefix/'config')
        try:
            await asyncio.wait_for(control.startup(),.5)
            await observed_upgrade_wait(control)
            assert control.status('manager')['collector_state']=='waiting_upgrade'
            assert called==[], 'Durable uncertainty must block login after all file locks are released'
            assert config_fingerprint(prefix/'config')==before
        finally: await control.shutdown()
    asyncio.run(run())


def test_shutdown_cancels_waiting_startup_and_lock_release_cannot_start_late(fenced_site):
    prefix,directory,_=fenced_site
    async def run():
        control,called,ready=control_for(directory)
        with exclusive(prefix/'state/upgrade/operation.lock'):
            await asyncio.wait_for(control.startup(),.5)
            await asyncio.wait_for(control.shutdown(),1)
            assert called==[]
        # A full event-loop turn allows any queued callback to run; shutdown must
        # have joined its waiter rather than leave delayed work armed.
        tick=asyncio.Event();asyncio.get_running_loop().call_soon(tick.set);await tick.wait()
        assert called==[] and not ready.is_set()
        assert not control.status('manager')['collector_active']
    asyncio.run(run())


def test_credential_status_does_not_initialize_upgrade_database(fenced_site):
    _,directory,state=fenced_site
    control,_,_=control_for(directory)
    control.status('manager')
    assert not (state/'upgrade/upgrades.db').exists()


def test_refresh_login_holds_all_upgrade_shared_locks_until_io_finishes_but_not_entire_stream(fenced_site):
    prefix,directory,_=fenced_site
    save_quote(identity('synthetic-saved'),directory)
    entered=threading.Event();release=threading.Event()
    async def run():
        ready=asyncio.Event()
        def login(*args):
            entered.set()
            if not release.wait(8):raise AssertionError('Synthetic login was not released')
            return {'cookie':'sid=synthetic-fresh','sid':'synthetic-fresh'}
        async def session(values,update):
            if values['sid']!='synthetic-fresh':raise explicit_auth_rejection()
            update(state='streaming');ready.set();await asyncio.Event().wait()
        control=QuoteControl(directory=directory,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        try:
            await control.start('manager',persist=False)
            assert await asyncio.to_thread(entered.wait,3)
            for name in ('state/upgrade/operation.lock','.xunjia-incremental.lock','.xunjia-deploy.lock'):
                with pytest.raises(BlockingIOError):
                    with exclusive(prefix/name):pass
            release.set();await asyncio.wait_for(ready.wait(),3)
            assert control.status('manager')['collector_active']
            for name in ('state/upgrade/operation.lock','.xunjia-incremental.lock','.xunjia-deploy.lock'):
                with exclusive(prefix/name):pass
        finally:release.set();await control.shutdown()
    asyncio.run(run())


def test_application_readiness_can_serve_while_remote_operation_defers_collector(fenced_site,tmp_path):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.auth import AuthConfig
    prefix,directory,_=fenced_site
    control,called,_=control_for(directory)
    app=create_app(database_url='sqlite:///'+str(tmp_path/'business.db'),enable_background=False,
        quote_control=control,auth_config=AuthConfig(sso_secret='synthetic',session_secret='s'*40, state_dir=str(tmp_path / "state")))
    before=config_fingerprint(prefix/'config')
    with exclusive(prefix/'state/upgrade/operation.lock'):
        with TestClient(app) as client:
            response=client.get('/api/health/ready')
            assert response.status_code==200,response.text
            assert called==[]
            assert config_fingerprint(prefix/'config')==before


def test_active_stream_expiring_during_upgrade_waits_without_logging_in_or_consuming_recovery(fenced_site):
    prefix,directory,_=fenced_site
    save_quote(identity('synthetic-saved'),directory)
    async def run():
        first=asyncio.Event();expire=asyncio.Event();refreshed=asyncio.Event();logins=[]
        def login(*args):logins.append(True);return {'cookie':'sid=synthetic-fresh','sid':'synthetic-fresh'}
        async def session(values,update):
            update(state='streaming')
            if values['sid']!='synthetic-fresh':
                first.set();await expire.wait();raise explicit_auth_rejection()
            refreshed.set();await asyncio.Event().wait()
        control=QuoteControl(directory=directory,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        try:
            await control.start('manager',persist=False);await asyncio.wait_for(first.wait(),2)
            before=config_fingerprint(prefix/'config')
            with exclusive(prefix/'state/upgrade/operation.lock'):
                expire.set()
                await observed_upgrade_wait(control)
                assert control.status('manager')['collector_state']=='waiting_upgrade'
                assert logins==[] and config_fingerprint(prefix/'config')==before
            await asyncio.wait_for(refreshed.wait(),6)
            assert logins==[True]
            assert control.status('manager')['collector_state']=='streaming'
        finally:await control.shutdown()
    asyncio.run(run())
