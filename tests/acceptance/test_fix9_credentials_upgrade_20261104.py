"""Credential runtime vs deployment protection; actual legacy reader and transitions.

All accounts and services are synthetic. The legacy module fixture is the exact
3de80487 packaged server/quote_credentials.py (SHA256 41bbd973c8f9cc8597c9e91b9681252125c13ca6dbd9b27327400a79be56b865).
"""
import asyncio
import importlib.util
import json
from pathlib import Path
import uuid

import pytest

from collector.qb_gateway import QuoteAuthenticationError
from tests.acceptance.test_fix9_quotes_20261104 import explicit_auth_rejection
from server import quote_credentials as credentials
from server.quote_control import QuoteControl
from tests.acceptance.test_fix9_credential_atomicity_20261104 import identity
from tests.release.test_deployment_contract import FastManager, FakeService, bundle, manifest, dm
from tests.release.test_incremental_capsule import case as capsule_case, installed, FakeManager
from tests.acceptance.test_upgrade_recovery_20261030 import installed as recovery_site
from deploy import upgrade_recovery
from common import config_fingerprint

LEGACY=Path(__file__).with_name('fixtures')/'quote_credentials_3de80487.py'
CURRENT=Path(credentials.__file__)


def load_credentials(path):
    spec=importlib.util.spec_from_file_location('credential_fixture_'+uuid.uuid4().hex,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('legacy_saved',[False,True])
def test_first_status_read_does_not_change_upgrade_protected_configuration(tmp_path,legacy_saved):
    config=tmp_path/'config'; config.mkdir()
    (config/'xunjia.env').write_text('SYNTHETIC_PROTECTED=unchanged\n')
    directory=config/'innodealing'
    if legacy_saved: load_credentials(LEGACY).save_quote(identity('synthetic-old'),directory)
    before=config_fingerprint(config)
    view=credentials.public_view(directory)
    assert view['account']==('synthetic-old' if legacy_saved else '')
    assert config_fingerprint(config)==before, 'A status read must not invalidate upgrade/recovery config protection'


@pytest.mark.parametrize('change',['account','password'])
def test_operator_identity_or_password_change_remains_visible_to_config_protection(tmp_path,change):
    config=tmp_path/'config';directory=config/'innodealing'
    credentials.save_quote(identity('synthetic-old'),directory)
    before=config_fingerprint(config)
    values=identity('synthetic-new') if change=='account' else {**identity('synthetic-old'),'password':'synthetic-changed-password'}
    credentials.save_quote(values,directory,expected_revision=credentials.public_view(directory)['revision'])
    assert config_fingerprint(config)!=before, 'Runtime exclusions must not hide operator credential changes'


@pytest.mark.parametrize('stage',['rollback','reupgrade'])
def test_installed_legacy_rollback_and_reupgrade_keep_latest_complete_identity(tmp_path,stage):
    prefix=tmp_path/'site';service=FakeService()
    old=bundle(tmp_path,'old-3de')
    (old/'app/server/quote_credentials.py').write_bytes(LEGACY.read_bytes());manifest(old)
    manager=FastManager(old,prefix,service,timeout=0,poll=0)
    manager.install()
    directory=prefix/'config/innodealing'
    load_credentials(prefix/'app/server/quote_credentials.py').save_quote(identity('synthetic-A'),directory)
    new=bundle(tmp_path,'new-fix9')
    (new/'app/server/quote_credentials.py').write_bytes(CURRENT.read_bytes());manifest(new)
    manager.bundle=new;manager.install()
    load_credentials(prefix/'app/server/quote_credentials.py').save_quote(identity('synthetic-B'),directory)
    manager.rollback()
    legacy=load_credentials(prefix/'app/server/quote_credentials.py')
    if stage=='rollback':
        assert legacy.snapshot(directory)==identity('synthetic-B'), 'Rollback must not silently authenticate the old account'
    else:
        legacy.save_quote(identity('synthetic-C'),directory)
        manager.install()
        actual=load_credentials(prefix/'app/server/quote_credentials.py').snapshot(directory)
        assert actual==identity('synthetic-C'), 'Reupgrade must retain the operator update made while rolled back'


def prepare_enabled_collector(prefix):
    directory=prefix/'config/innodealing'
    credentials.save_quote(identity('synthetic-saved'),directory)
    # This is the documented persisted explicit-start intent, not auto-authority.
    (directory/'collector-state.json').write_text(json.dumps({'enabled':True}))
    (directory/'collector-state.json').chmod(0o600)
    return directory


def run_new_startup_and_refresh(directory):
    async def run():
        ready=asyncio.Event();logins=[]
        def login(account,password):
            assert (account,password)==('synthetic-saved','synthetic-saved-password')
            logins.append(account)
            return {'cookie':'sid=synthetic-refreshed','sid':'synthetic-refreshed'}
        async def session(values,update):
            if values['sid']!='synthetic-refreshed':raise explicit_auth_rejection()
            update(state='streaming',quotes_written=1);ready.set()
            await asyncio.Event().wait()
        control=QuoteControl(directory=directory,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        try:
            await control.startup()
            await asyncio.wait_for(ready.wait(),2)
            assert logins==['synthetic-saved']
            assert credentials.snapshot(directory)['sid']=='synthetic-refreshed'
        finally: await control.shutdown()
    asyncio.run(run())


def test_new_startup_refresh_does_not_trigger_incremental_config_changed(capsule_case,monkeypatch):
    from tests.release.test_incremental_capsule import set_fixture_control
    set_fixture_control(monkeypatch)
    payload,prefix,nginx=installed(capsule_case)
    directory=prepare_enabled_collector(prefix)
    manager=FakeManager(payload,prefix)
    async def run():
        ready=asyncio.Event();logins=[];loop=asyncio.get_running_loop()
        def login(*args):logins.append(True);return {'cookie':'sid=synthetic-fresh','sid':'synthetic-fresh'}
        async def session(values,update):
            if values['sid']!='synthetic-fresh':raise explicit_auth_rejection()
            update(state='streaming');ready.set();await asyncio.Event().wait()
        control=QuoteControl(directory=directory,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        before=config_fingerprint(prefix/'config')
        def install():
            manager.calls.append('install')
            # The deploy worker still owns its real exclusive incremental lock.
            asyncio.run_coroutine_threadsafe(control.startup(),loop).result(timeout=2)
            assert logins==[] and config_fingerprint(prefix/'config')==before
            return {'release_id':'synthetic-new'}
        manager.install=install
        try:
            result=await asyncio.to_thread(capsule_case.module.deploy,payload,prefix,apply=True,
                manager_factory=lambda *_:manager,mount_function=lambda:{},nginx_config=nginx)
            assert result['status']=='UPGRADE_APPLIED_LOCAL_CHECKS_PASSED'
            assert 'rollback' not in manager.calls
            await asyncio.wait_for(ready.wait(),6)
            assert logins==[True]
        finally:await control.shutdown()
    asyncio.run(run())


def test_unowned_refresh_remains_config_conflict_without_completed_restore_proof(recovery_site):
    directory=prepare_enabled_collector(recovery_site.prefix)
    baseline=upgrade_recovery.snapshot_baseline(recovery_site.prefix)
    run_new_startup_and_refresh(directory)
    with pytest.raises(dm.DeployError,match='RECOVERY_CONFIG_CHANGED'):
        upgrade_recovery.recover_job(recovery_site.prefix,'a'*32,baseline)
    assert recovery_site.manager.current()==recovery_site.original
