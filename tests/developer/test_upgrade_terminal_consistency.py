"""A diagnostic failure after successful installation must never initiate a rollback."""
import hashlib
import json
import sqlite3

import pytest

from deploy import remote_upgrade as worker
from server.upgrade_control import UpgradeControl, UpgradeStore
from server.upgrade_diagnostics import _schema, publish_terminal_notice

JOB = 'c' * 32
OLD = 'a' * 64
NEW = 'b' * 64


def prepare(tmp_path, monkeypatch, *, installed=OLD):
    for name in ('config','app'):
        (tmp_path/name).mkdir()
    (tmp_path/'config/xunjia.env').write_text('')
    version = tmp_path/'app/VERSION.json'
    version.write_text(json.dumps({'build_id':installed}))
    store = UpgradeStore(tmp_path/'state/upgrade')
    stage = store.root/'jobs'/JOB
    stage.mkdir(parents=True)
    package = stage/'package.zip'
    package.write_bytes(b'synthetic upgrade')
    package.chmod(0o600)
    sha = hashlib.sha256(package.read_bytes()).hexdigest()
    with store.db() as db:
        db.execute("INSERT INTO job(id,state,owner,created_at,updated_at,package_sha256) VALUES(?,'queued','operator',1,1,?)",(JOB,sha))
    store.set('input:'+JOB,{'kind':'signed_local','sha256':sha})
    monkeypatch.setattr(worker,'load_channel',lambda p:{'operators':['operator'],'site_id':'isolated','public_key':'synthetic'})
    monkeypatch.setattr('relay.upgrade_package.verify_package',lambda *a:({'target_build':NEW},b'synthetic installer'))
    monkeypatch.setattr(worker,'register_artifact',lambda *a: None)
    monkeypatch.setattr(worker,'snapshot_baseline',lambda p:{'build_id':json.loads(version.read_bytes())['build_id']})
    calls=[]
    def apply(stage,base,prefix,*,apply):
        if apply:
            calls.append('install')
            version.write_text(json.dumps({'build_id':NEW}))
        return {'status':'UPGRADE_APPLIED_LOCAL_CHECKS_PASSED' if apply else 'CHECK_PASSED_NO_SERVICE_CHANGES','build_id':NEW,'bundle':str(tmp_path/'bundle')}
    def rollback(*args):
        calls.append('rollback')
        version.write_text(json.dumps({'build_id':OLD}))
        return {'rollback':'restored','health':'ready'}
    monkeypatch.setattr(worker,'apply_capsule',apply)
    monkeypatch.setattr(worker,'recover_job',rollback)
    return store,stage,calls


def block_events(store, code):
    with store.db() as db:
        _schema(db)
        db.execute(f"""CREATE TRIGGER fail_notice BEFORE INSERT ON upgrade_event WHEN NEW.code='{code}'
                       BEGIN SELECT RAISE(ABORT,'synthetic diagnostic I/O'); END""")


def check_notice(store, code):
    assert store.get('terminal_notice:'+JOB)['code']==code
    with store.db() as db:
        db.execute('DROP TRIGGER fail_notice')
    for _ in range(2):
        publish_terminal_notice(store,JOB)
    with store.db() as db:
        assert db.execute('SELECT count(*) FROM upgrade_event WHERE job_id=? AND code=?',(JOB,code)).fetchone()[0]==1
    assert store.get('terminal_notice:'+JOB) is None


@pytest.mark.parametrize('same', [False,True])
def test_diagnostic_write_cannot_reverse_verified_result(tmp_path,monkeypatch,same):
    store,stage,calls=prepare(tmp_path,monkeypatch,installed=NEW if same else OLD)
    code='ALREADY_INSTALLED' if same else 'UPGRADE_SUCCEEDED'
    block_events(store,code)
    worker.run(tmp_path,JOB)
    job=store.job(JOB)
    result=json.loads(job['result'])
    assert job['state']=='succeeded'
    assert result['phase']=='succeeded' and result['health']==('unverified' if same else 'ready')
    assert calls==([] if same else ['install'])
    check_notice(store,code)


def test_restoration_notification_failure(tmp_path,monkeypatch):
    store,stage,calls=prepare(tmp_path,monkeypatch)
    apply=worker.apply_capsule
    def fail_install(*args,**kwargs):
        if kwargs['apply']:
            calls.append('install')
            raise ValueError('FAKE_INSTALL_FAILED')
        return apply(*args,**kwargs)
    monkeypatch.setattr(worker,'apply_capsule',fail_install)
    block_events(store,'UPGRADE_ROLLBACK_SUCCEEDED')
    worker.run(tmp_path,JOB)
    worker.run(tmp_path,JOB)
    assert store.job(JOB)['code']=='UPGRADE_ROLLBACK_SUCCEEDED'
    assert store.get('recovery:'+JOB)['state']=='complete'
    assert calls==['install','rollback']
    check_notice(store,'UPGRADE_ROLLBACK_SUCCEEDED')


@pytest.mark.parametrize('tamper',[False,True])
def test_interrupted_final_commit_is_reconciled_without_reinstall(tmp_path,monkeypatch,tamper):
    store,stage,calls=prepare(tmp_path,monkeypatch)
    with store.db() as db:
        db.execute("""CREATE TRIGGER fail_commit BEFORE UPDATE OF state ON job WHEN NEW.state='succeeded'
                      BEGIN SELECT RAISE(ABORT,'synthetic commit I/O'); END""")
    with pytest.raises(sqlite3.DatabaseError):
        worker.run(tmp_path,JOB)
    assert store.job(JOB)['state']=='installing'
    assert (stage/'verified-install.json').is_file()
    with store.db() as db:
        db.execute('DROP TRIGGER fail_commit')
    if tamper:
        (stage/'package.zip').write_bytes(b'changed after install')
    healthy=worker.snapshot_baseline
    def unavailable(_):
        raise OSError('health briefly unavailable')
    monkeypatch.setattr(worker,'snapshot_baseline',unavailable)
    worker.run(tmp_path,JOB)
    assert store.job(JOB)['code']=='UPGRADE_FINALIZATION_UNCONFIRMED'
    monkeypatch.setattr(worker,'snapshot_baseline',healthy)
    control=UpgradeControl(tmp_path)
    monkeypatch.setattr(control,'configured',lambda:{'operators':['operator']})
    monkeypatch.setattr('server.upgrade_control._unit_quiescent',lambda *args:True)
    control.resume()
    assert store.job(JOB)['state']==('unknown' if tamper else 'succeeded')
    assert calls==['install']


def test_interrupted_download_retains_last_durable_phase(tmp_path,monkeypatch):
    store,stage,calls=prepare(tmp_path,monkeypatch)
    store.update(JOB,'downloading')
    store.detail(JOB,phase='downloading',rollback='not_needed')
    worker.recover_interrupted(store,tmp_path,store.job(JOB),stage)
    job=store.job(JOB)
    assert job['state']=='unknown' and json.loads(job['result'])['phase']=='downloading'
    assert not calls


def test_manual_final_check_after_automatic_budget(tmp_path,monkeypatch):
    store,stage,calls=prepare(tmp_path,monkeypatch)
    worker.run(tmp_path,JOB)
    store.update(JOB,'unknown',code='UPGRADE_FINALIZATION_UNCONFIRMED')
    store.set('final_check:'+JOB,{'attempts':3,'next_at':0})
    control=UpgradeControl(tmp_path)
    monkeypatch.setattr(control,'configured',lambda:{'operators':['operator']})
    monkeypatch.setattr(control,'status',lambda owner:store.job(JOB))
    monkeypatch.setattr('server.upgrade_control._unit_quiescent',lambda *args:True)
    control.resume()
    assert store.job(JOB)['state']=='unknown'
    with pytest.raises(PermissionError):
        control.recover('revoked',JOB)
    assert control.recover('operator',JOB)['state']=='succeeded'
    assert calls==['install']


def test_structured_error_keeps_code_only(tmp_path,monkeypatch):
    from deploy.common import DeployError
    store,_,calls=prepare(tmp_path,monkeypatch)
    def fail_before_install(*args,**kwargs):
        raise DeployError('CONFIG_PERMISSIONS','synthetic detail must stay private')
    monkeypatch.setattr(worker,'apply_capsule',fail_before_install)
    worker.run(tmp_path,JOB)
    job=store.job(JOB)
    assert job['state']=='failed' and job['code']=='CONFIG_PERMISSIONS'
    assert 'synthetic detail' not in job['result']
    assert calls==[]
