"""XCR07: real config loading, SQLite commits and owned child os._exit faults."""
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from relay.gateway_paths import CONTRACT, InstitutionKeys
from server.institution_runtime import InstitutionRuntime
from server.institution_settings import atomic_write
from server.institution_transition import ConfigTransition
from server.negotiation.application_store import ApplicationStore
from server.transports import TransportRouter
from tests.institution_test_support import Paths, AUTH, YAML, BASE
from tests.tls_material import tls_config


def configured(root):
    auth=root/'auth.yaml';atomic_write(auth,YAML.encode());config=root/'institution.json'
    atomic_write(config,json.dumps({'contract':CONTRACT,'base_url':BASE,'auth_file':auth.name,**tls_config()}).encode())
    store=ApplicationStore('sqlite:///'+str(root/'business.db'),initialize=True)
    store.bind_account('owner','account','wb')
    with store.write('owner') as tx:
        tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps({
            'relay_contract':CONTRACT,'relay_institution_id':InstitutionKeys.from_auth(AUTH).institution_id,
            'context_id':'old-context','context_ready':True}),'owner'))
    runtime=InstitutionRuntime(store,TransportRouter({}),config,root/'state');runtime.background_enabled=False
    return store,runtime,config


def save_with_fault(root,stage):
    store=ApplicationStore('sqlite:///'+str(root/'business.db'))
    config=root/'institution.json'
    runtime=InstitutionRuntime(store,TransportRouter({}),config,root/'state');runtime.background_enabled=False
    wire=Paths();recover=ConfigTransition.recover
    def synthetic_http(opener,request,*args,**kwargs):
        assert urlsplit(request.full_url).hostname.endswith('.invalid')
        return wire.open(request,kwargs.get('timeout',15))
    def crash_write(path,data):
        atomic_write(path,data)
        if stage=='file-replaced' and Path(path)==config:os._exit(73)
    def crash_recover(self):
        if stage=='db-committed' and self.journal.exists():os._exit(73)
        return recover(self)
    with patch('urllib.request.OpenerDirector.open',synthetic_http), \
         patch('server.institution_runtime.atomic_write',crash_write), \
         patch.object(ConfigTransition,'recover',crash_recover):
        runtime.settings_save('owner',{'base_url':'https://new.invalid',
            'expected_revision':hashlib.sha256(config.read_bytes()).hexdigest(), 'config_yaml':json.dumps({'key':runtime.auth.key,'sm4_key':runtime.auth.sm4_key.decode('utf8')})})


@pytest.mark.parametrize('stage',['file-replaced','db-committed'])
def test_uncatchable_exit_recovers_consistent_file_and_database_before_runtime_load(tmp_path,stage):
    store,runtime,config=configured(tmp_path);before=config.read_bytes()
    child=multiprocessing.get_context('fork').Process(target=save_with_fault,args=(tmp_path,stage))
    child.start();child.join(20)
    if child.is_alive():
        child.terminate();child.join(5)
        pytest.fail('Owned crash child did not reach its fault boundary')
    assert child.exitcode==73
    assert json.loads(config.read_bytes())['base_url']=='https://new.invalid'
    assert ConfigTransition(config,store).journal.exists()
    reopened=InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    with store.db.transaction(write=False) as tx:
        retired=tx.execute("SELECT COUNT(*) n FROM xj2_audit WHERE kind='workspace_retired'").fetchone()['n']
    if stage=='file-replaced':
        assert config.read_bytes()==before
        assert store.binding_for('owner')['account_uid']=='account'
        assert reopened.config['base_url']==BASE and retired==0
    else:
        assert store.binding_for('owner') is None
        assert reopened.config['base_url']=='https://new.invalid' and retired==1
    assert not ConfigTransition(config,store).journal.exists()
    # Recovery is idempotent and does not manufacture a new workspace retirement.
    again=InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    assert again.applied_revision==reopened.applied_revision


@pytest.mark.parametrize('fault',['conflicting-file','corrupt-journal'])
def test_unprovable_configuration_recovery_blocks_runtime_before_load(tmp_path,monkeypatch,fault):
    store,runtime,config=configured(tmp_path)
    transition=ConfigTransition(config,store)
    before=config.read_bytes();after=before.replace(BASE.encode(),b'https://new.invalid')
    transition.prepare('owner',before,after)
    if fault=='conflicting-file':atomic_write(config,b'{"unexpected":"external revision"}')
    else:
        journal=json.loads(transition.journal.read_bytes());journal['after']='tampered'
        atomic_write(transition.journal,json.dumps(journal).encode())
    loaded=[];monkeypatch.setattr(InstitutionRuntime,'load',lambda self:loaded.append(True))
    with pytest.raises(ValueError,match='INSTITUTION_CONFIG_RECOVERY_(CONFLICT|CORRUPT)'):
        InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    assert not loaded and transition.journal.exists()
    assert store.binding_for('owner')['account_uid']=='account'


def synthetic_gateway(monkeypatch):
    wire=Paths()
    def synthetic_http(opener,request,*args,**kwargs):
        assert urlsplit(request.full_url).hostname.endswith('.invalid')
        return wire.open(request,kwargs.get('timeout',15))
    monkeypatch.setattr('urllib.request.OpenerDirector.open',synthetic_http)


@pytest.mark.parametrize('commit_outcome',['rolled-back','committed','unreadable'])
def test_commit_exception_uses_durable_marker_or_blocks_without_claiming_rollback(tmp_path,monkeypatch,commit_outcome):
    from contextlib import contextmanager
    store,runtime,config=configured(tmp_path);before=config.read_bytes()
    synthetic_gateway(monkeypatch)
    original=store.db.transaction;mark=ConfigTransition.mark_committed;armed=[False];failed=[False]
    def arm(self,tx,value):
        mark(self,tx,value);armed[0]=True
    @contextmanager
    def transaction(*,write=True):
        if failed[0] and commit_outcome=='unreadable':raise OSError('synthetic database unavailable')
        with original(write=write) as tx:
            yield tx
            if write and armed[0] and not failed[0] and commit_outcome!='committed':
                failed[0]=True;raise OSError('synthetic commit failed before durability')
        if write and armed[0] and not failed[0] and commit_outcome=='committed':
            failed[0]=True;raise OSError('synthetic commit response lost after durability')
    monkeypatch.setattr(ConfigTransition,'mark_committed',arm)
    monkeypatch.setattr(store.db,'transaction',transaction)
    with pytest.raises(ValueError) as caught:
        runtime.settings_save('owner',{'base_url':'https://new.invalid','expected_revision':hashlib.sha256(before).hexdigest(), 'config_yaml':json.dumps({'key':runtime.auth.key,'sm4_key':runtime.auth.sm4_key.decode('utf8')})})
    assert failed[0]
    if commit_outcome=='unreadable':
        assert str(caught.value)=='INSTITUTION_CONFIG_RECOVERY_REQUIRED'
        assert ConfigTransition(config,store).journal.exists()
        assert runtime.transport.adapters=={}
        with pytest.raises(OSError,match='database unavailable'):
            InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    monkeypatch.setattr(store.db,'transaction',original)
    restored=InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    if commit_outcome=='committed':
        assert '新配置已保存' in str(caught.value)
        assert restored.config['base_url']=='https://new.invalid'
        assert store.binding_for('owner') is None
    else:
        assert config.read_bytes()==before and restored.config['base_url']==BASE
        assert store.binding_for('owner')['account_uid']=='account'
    assert not ConfigTransition(config,store).journal.exists()


def test_concurrent_same_revision_writers_preserve_one_commit_and_reject_loser(tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    store,first,config=configured(tmp_path);synthetic_gateway(monkeypatch)
    second=InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state');second.background_enabled=False
    revision=hashlib.sha256(config.read_bytes()).hexdigest();barrier=Barrier(2)
    def attempt(runtime,url):
        barrier.wait(timeout=10)
        try:
            runtime.settings_save('owner',{'base_url':url,'expected_revision':revision, 'config_yaml':json.dumps({'key':runtime.auth.key,'sm4_key':runtime.auth.sm4_key.decode('utf8')})})
            return 'saved',url
        except ValueError as exc:return 'rejected',str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(attempt,first,'https://first.invalid');b=pool.submit(attempt,second,'https://second.invalid')
        results=[a.result(timeout=20),b.result(timeout=20)]
    assert sorted(x[0] for x in results)==['rejected','saved']
    assert '配置已经变化' in next(x[1] for x in results if x[0]=='rejected')
    assert json.loads(config.read_bytes())['base_url']==next(x[1] for x in results if x[0]=='saved')
    with store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT COUNT(*) n FROM xj2_audit WHERE kind='workspace_retired'").fetchone()['n']==1
    assert not ConfigTransition(config,store).journal.exists()


def test_startup_holds_configuration_lock_through_actual_load_without_pending_journal(tmp_path,monkeypatch):
    import fcntl
    store,runtime,config=configured(tmp_path)
    original=InstitutionRuntime.load;checked=[]
    def protected_load(self):
        # Runtime serialization moved out of the upgrade-protected config tree.
        lock=ConfigTransition(config,store,lock_dir=self.root/'config-locks').lock
        assert lock.is_relative_to(tmp_path/'state')
        fd=os.open(lock,os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            checked.append(True)
            return original(self)
        finally:os.close(fd)
    monkeypatch.setattr(InstitutionRuntime,'load',protected_load)
    loaded=InstitutionRuntime(store,TransportRouter({}),config,tmp_path/'state')
    assert checked==[True] and loaded.config['base_url']==BASE


def test_stale_runtime_blocks_old_transport_then_reloads_current_credentials_before_blank_key_save(tmp_path):
    from relay.file_gateway import GatewayAuth
    store,runtime,config=configured(tmp_path)
    updated=tmp_path/'rotated-auth.yaml'
    atomic_write(updated,b'key: synthetic-rotated-key\nsm4_key: ABCDEFGHIJKLMNOP\n')
    settings=json.loads(config.read_bytes());settings.update(base_url='https://rotated.invalid',auth_file=updated.name)
    atomic_write(config,json.dumps(settings).encode());current=config.read_bytes()
    runtime.transport.adapters[('owner','account','oss')]=object()
    assert runtime.availability('wb','account')['code']=='INSTITUTION_CONFIG_STALE'
    assert runtime.current_adapter('owner') is None
    runtime.tick()
    assert runtime.errors['configuration']=='INSTITUTION_CONFIG_STALE'
    result=runtime.settings_save('owner',{'base_url':settings['base_url'],'config_yaml':'',
        'expected_revision':hashlib.sha256(current).hexdigest()})
    assert result['saved'] is True and config.read_bytes()==current
    assert runtime.auth==GatewayAuth.from_file(updated)
    assert runtime.transport.adapters=={}
    assert runtime.applied_revision==hashlib.sha256(current).hexdigest()
