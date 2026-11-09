"""Actual recovery producer through worker and SQLite, plus pinned old consumers."""
import importlib.util
import json
import sys
import uuid

import pytest

from deploy import remote_upgrade as worker,upgrade_recovery
from server.upgrade_control import UpgradeStore
from tests.acceptance.test_page_upgrade_5eab_20261030 import (
    baseline_source_verified,FIELD_BUILD,RECOVERY_BUILD,DSL_BUILD,
)
from tests.acceptance.test_upgrade_recovery_20261030 import installed as recovery_site,transaction,JOB
from tests.release.test_deployment_contract import dm


def load_module(path):
    name='verified_legacy_'+uuid.uuid4().hex
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module
    search_path=list(sys.path)
    bytecode_policy=sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode=True
        spec.loader.exec_module(module)
    finally:
        sys.path[:]=search_path
        sys.dont_write_bytecode=bytecode_policy
    return module


def test_pinned_consumer_loader_never_adds_bytecode_to_retained_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'dont_write_bytecode', False)
    source = tmp_path / 'retained_consumer.py'
    source.write_text('VALUE = "synthetic pinned consumer"\n')
    before = set(tmp_path.rglob('*'))
    module = load_module(source)
    assert module.VALUE == 'synthetic pinned consumer'
    assert set(tmp_path.rglob('*')) == before, 'Pinned artifact imports must not create __pycache__ or pyc'
    assert sys.dont_write_bytecode is False, 'The loader must restore its caller bytecode policy'


def completed_restoration(case):
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    _,journal,txn=transaction(case)
    with case.manager.lock():case.manager.restore(txn)
    # Later edits are only reconcilable through the real owned/same-boot receipt.
    (case.prefix/'config/retained-operator-edit.txt').write_text('synthetic later edit')
    return baseline,journal


def make_job(store,state='installing'):
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,code) VALUES(?,?,?,?,?,?)',
                   (JOB,state,'synthetic',1,1,'UPGRADE_ROLLBACK_FAILED' if state=='unknown' else ''))


@pytest.mark.parametrize('state',['installing','unknown'])
def test_real_completed_recovery_result_closes_worker_sqlite_state(recovery_site,monkeypatch,state):
    case=recovery_site;baseline,journal=completed_restoration(case)
    store=UpgradeStore(case.prefix/'state/upgrade');make_job(store,state)
    stage=store.root/'jobs'/JOB;stage.mkdir(parents=True,mode=0o700)
    (stage/'baseline.json').write_text(json.dumps(baseline));(stage/'baseline.json').chmod(0o600)
    protected=(dm.config_fingerprint(case.prefix/'config'),journal.read_bytes(),case.manager.current())
    stopped=[]
    monkeypatch.setattr(worker,'stop_installer',lambda unit,prefix:stopped.append((unit,prefix)))
    def forbidden_write(*args,**kwargs):pytest.fail('Completed restoration must not rewrite deployment records')
    monkeypatch.setattr(dm,'atomic_json',forbidden_write)
    case.service.calls.clear()
    assert worker.recover_job is upgrade_recovery.recover_job, 'Exercise the real producer, never a returned-dict stub'
    worker.recover_interrupted(store,case.prefix,store.latest(),stage)
    job=store.latest();recovery=store.get('recovery:'+JOB)
    assert (job['state'],job['code'])==('failed','UPGRADE_ROLLBACK_SUCCEEDED')
    assert json.loads(job['result'])=={'phase':'failed','rollback':'restored','health':'ready',
        'previous_build':baseline['build_id'],'code':'UPGRADE_WORKER_INTERRUPTED'}
    assert recovery=={'attempts':1,'state':'complete','code':'UPGRADE_ROLLBACK_SUCCEEDED'}
    assert stopped==[('xunjia-upgrade-apply-'+JOB+'.service',case.prefix)]
    assert not {'start','stop'}.intersection(case.service.calls)
    assert (dm.config_fingerprint(case.prefix/'config'),journal.read_bytes(),case.manager.current())==protected


@pytest.mark.parametrize('build',[RECOVERY_BUILD,DSL_BUILD])
def test_real_result_is_accepted_by_pinned_legacy_detail_and_worker(recovery_site,monkeypatch,build):
    case=recovery_site;baseline,journal=completed_restoration(case)
    legacy_store=load_module(baseline_source_verified(build,'app/server/upgrade_control.py'))
    legacy_worker=load_module(baseline_source_verified(build,'deploy/remote_upgrade.py'))
    store=legacy_store.UpgradeStore(case.prefix/'state/upgrade');make_job(store)
    actual=upgrade_recovery.recover_job(case.prefix,JOB,baseline)
    assert actual=={'rollback':'restored','health':'ready','previous_build':baseline['build_id']}
    store.detail(JOB,phase='failed',**actual,code='UPGRADE_WORKER_INTERRUPTED')
    stage=store.root/'jobs'/JOB;stage.mkdir(parents=True,mode=0o700)
    (stage/'baseline.json').write_text(json.dumps(baseline));(stage/'baseline.json').chmod(0o600)
    # Wire the actual new producer to the actual older consumer, as a surviving
    # worker may do. Only its external installer-stop boundary is synthetic.
    monkeypatch.setattr(legacy_worker,'recover_job',upgrade_recovery.recover_job)
    monkeypatch.setattr(legacy_worker,'stop_installer',lambda *args:None)
    protected=(dm.config_fingerprint(case.prefix/'config'),journal.read_bytes(),case.manager.current())
    case.service.calls.clear()
    legacy_worker.recover_interrupted(store,case.prefix,store.latest(),stage)
    job=store.latest()
    assert (job['state'],job['code'])==('failed','UPGRADE_ROLLBACK_SUCCEEDED')
    assert json.loads(job['result'])=={'phase':'failed',**actual,'code':'UPGRADE_WORKER_INTERRUPTED'}
    assert (dm.config_fingerprint(case.prefix/'config'),journal.read_bytes(),case.manager.current())==protected
    assert not {'start','stop'}.intersection(case.service.calls)


def test_5eab_existing_result_storage_accepts_real_result_without_inventing_detail_api(recovery_site):
    case=recovery_site;baseline,_=completed_restoration(case)
    old=load_module(baseline_source_verified(FIELD_BUILD,'app/server/upgrade_control.py'))
    old_worker=load_module(baseline_source_verified(FIELD_BUILD,'deploy/remote_upgrade.py'))
    assert 'detail' not in old.UpgradeStore.__dict__
    assert 'recover_interrupted' not in old_worker.__dict__
    store=old.UpgradeStore(case.prefix/'state/upgrade');make_job(store)
    result=upgrade_recovery.recover_job(case.prefix,JOB,baseline)
    assert result=={'rollback':'restored','health':'ready','previous_build':baseline['build_id']}
    store.update(JOB,'failed',code='UPGRADE_ROLLBACK_SUCCEEDED',result=json.dumps(result))
    assert json.loads(store.latest()['result'])==result
