from server.upgrade_log_outbox import report_status
import json
import os
import time
from pathlib import Path

import pytest

from server import upgrade_log_outbox as outbox
from server import upgrade_retention as retention
from server.upgrade_control import UpgradeStore


def job_store(prefix, status='succeeded'):
    release=prefix/'releases'/'current-build'
    (release/'app').mkdir(parents=True)
    (release/'RELEASE.json').write_text('{}')
    (release/'app/VERSION.json').write_text(json.dumps({'build_id':'a'*64}))
    (prefix/'current').symlink_to(release)
    store=UpgradeStore(prefix/'state'/'upgrade')
    job='a'*32
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,1,1)',(job,status,'owner'))
    return store,job


def test_uncertain_upload_is_fenced_to_its_terminal_generation(tmp_path):
    store,job=job_store(tmp_path,'unknown')
    first=outbox.freeze_report(store,job)
    uncertain,raw=outbox.claim(store,job,first,'test')
    assert raw
    uncertain['state']='unknown'
    outbox.finish(store,job,uncertain)
    assert outbox.claim(store,job,first,'test')[1] is None

    store.update(job,'succeeded',code='ALREADY_INSTALLED')
    second=outbox.freeze_report(store,job)
    assert second!=first
    done,raw=outbox.claim(store,job,second,'test')
    assert raw
    done['state']='uploaded'
    outbox.finish(store,job,done)
    outbox.finish(store,job,uncertain)
    assert report_status(store,job)['sha256']==done['sha256']


def test_frozen_report_preserves_tail_across_detach_and_recovery(tmp_path,monkeypatch):
    store,job=job_store(tmp_path)
    old=store.root/'jobs'/job
    old.mkdir(parents=True)
    log=old/'apply.log';log.write_text('UPGRADE_SUCCEEDED\n')
    epoch=time.time()-40*86400
    os.utime(log,(epoch,epoch));os.utime(old,(epoch,epoch))
    retention.register_artifact(store,old,'job')
    with store.db() as db:
        row=db.execute('SELECT * FROM artifact WHERE path=?',(str(old),)).fetchone()
    original_remove=retention.remove_tree
    def interrupted(path,expected):
        with store.lock():  # Actual recursive disposal never owns job-admission permission.
            raise OSError('interrupted')
    monkeypatch.setattr(retention,'remove_tree',interrupted)
    with pytest.raises(OSError,match='interrupted'):
        retention._detach(row,store,tmp_path)
    assert not old.exists() and store.get('retention_detached')
    old.mkdir()
    fresh=old/'new-content';fresh.write_text('retained')
    monkeypatch.setattr(retention,'remove_tree',original_remove)
    retention._drain_detached(store)
    assert fresh.read_text()=='retained' and not store.get('retention_detached')
    record,raw=outbox.claim(store,job,outbox.freeze_report(store,job),'test')
    assert 'apply.log' in raw.decode() and record['state']=='sending'


def test_busy_network_upload_releases_operation_lock_and_deduplicates(tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace
    from server.upgrade_automation import upload_log
    from relay import file_gateway_connection
    from relay.file_gateway import GatewayAuth
    from server.upgrade_automation import scan_logs
    store,job=job_store(tmp_path)
    config=tmp_path/'config';config.mkdir()
    (config/'upgrade-channel.json').write_text('{}')
    (config/'xunjia.env').write_text('XUNJIA_INSTITUTION_CONFIG='+str(config/'connection.json')+'\n')
    (config/'xunjia.env').chmod(0o600)
    (config/'connection.json').write_text(json.dumps({'base_url':'https://example.invalid','auth_file':'auth.yml'}))
    (config/'auth.yml').write_text('placeholder')
    (config/'auth.yml').chmod(0o600)
    monkeypatch.setattr(GatewayAuth,'from_file',lambda _: GatewayAuth('fixture',b'x'*16))
    started,finish=Event(),Event()
    deliveries=[]
    class Gateway:
        def upload(self,name,raw):
            deliveries.append(name)
            started.set()
            assert finish.wait(5)
    monkeypatch.setattr(file_gateway_connection,'connection_client',lambda *a,**k:Gateway())
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker=pool.submit(upload_log,tmp_path,job)
        try:
            assert started.wait(5)
            with store.lock():pass
            scan_logs(SimpleNamespace(prefix=tmp_path,store=lambda:store))
        finally:finish.set()
        worker.result(timeout=5)
    assert len(deliveries)==1 and report_status(store,job)['state']=='uploaded'


def test_empty_terminal_notice_repaired_by_log_scan_without_upload(tmp_path):
    from types import SimpleNamespace
    from server.upgrade_automation import scan_logs
    store,job=job_store(tmp_path,'empty')
    (tmp_path/'config').mkdir();(tmp_path/'config/upgrade-channel.json').write_text('{}')
    key='terminal_notice:'+job
    store.set(key,{'at':time.time(),'phase':'empty','code':'UPGRADE_QUEUE_EMPTY','details':{}})
    control=SimpleNamespace(prefix=tmp_path,store=lambda:store)
    scan_logs(control);scan_logs(control)
    with store.db() as db:
        count=db.execute('SELECT COUNT(*) FROM upgrade_event WHERE job_id=? AND code=?',(job,'UPGRADE_QUEUE_EMPTY')).fetchone()[0]
    assert count==1 and store.get(key) is None and report_status(store,job)=={'state':'pending'}


def expired_partial(prefix):
    store,_=job_store(prefix)
    path=store.root/'bundles'/'.xunjia-incremental-fixture'
    path.mkdir(parents=True)
    item=path/'item';item.write_text('original')
    epoch=time.time()-40*86400
    os.utime(item,(epoch,epoch));os.utime(path,(epoch,epoch))
    retention.register_artifact(store,path,'partial')
    with store.db() as db:
        row=db.execute('SELECT * FROM artifact WHERE path=?',(str(path),)).fetchone()
    return store,path,row


def test_slow_history_and_tree_scans_finish_without_admission_lock(tmp_path,monkeypatch):
    store,path,row=expired_partial(tmp_path)
    records=tmp_path/'deployments';records.mkdir()
    for i in range(12):(records/f'{i}.json').write_text('{"phase":"COMMITTED"}')
    read_text=Path.read_text
    reads=[]
    def slow_history(item,*args,**kwargs):
        if item.parent==records:
            with store.lock():pass
            time.sleep(.105)
            reads.append(item.name)
        return read_text(item,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',slow_history)
    fingerprint=retention.fingerprint
    def slow_tree(tree,*args):
        with store.lock():pass
        if tree.name.startswith('.xunjia-retired-'):time.sleep(1.05)
        return fingerprint(tree,*args)
    monkeypatch.setattr(retention,'fingerprint',slow_tree)
    assert retention._detach(row,store,tmp_path)
    assert len(reads)==12 and not path.exists()


@pytest.mark.parametrize('change',['tree','conflict','new_reference','new_deployment','changed_deployment'])
def test_quarantine_rechecks_contents_references_and_deployments(tmp_path,monkeypatch,change):
    store,path,row=expired_partial(tmp_path)
    records=tmp_path/'deployments';records.mkdir()
    committed=records/'original.json';committed.write_text('{"phase":"COMMITTED"}')
    fingerprint=retention.fingerprint
    quarantined=[]
    def before_disposal(tree,*args):
        if tree.name.startswith('.xunjia-retired-'):
            quarantined.append(tree)
            if change in ('tree','conflict'):(tree/'item').write_text('changed')
            if change=='conflict':
                path.mkdir();(path/'item').write_text('replacement')
            if change=='new_reference':store.set('base_bundle',str(path))
            if change=='new_deployment':(records/'pending.json').write_text('{"phase":"STARTING"}')
            if change=='changed_deployment':committed.write_text('{"phase":"STARTING"}')
        return fingerprint(tree,*args)
    monkeypatch.setattr(retention,'fingerprint',before_disposal)
    assert not retention._detach(row,store,tmp_path)
    assert len(quarantined)==1 and store.get('retention_detached') is None
    if change=='conflict':
        assert (path/'item').read_text()=='replacement' and (quarantined[0]/'item').read_text()=='changed'
        assert store.get('retention_conflict:'+quarantined[0].name)['path']==str(path)
    else:
        assert (path/'item').read_text()==('changed' if change=='tree' else 'original')
        assert not quarantined[0].exists()


@pytest.mark.parametrize('status', ['uploaded', 'sending', 'unknown'])
def test_historical_delivery_cannot_authorize_upload_or_claim_current_success(tmp_path, status):
    from server.upgrade_log_outbox import claim, freeze_report
    store, job = job_store(tmp_path, 'succeeded')
    old = {'state':status,'sha256':'c'*64,'at':1}
    store.set('log_delivery:'+job,old)
    expected={'state':'unknown','code':'PREVIOUS_LOG_CONTENT_UNCONFIRMED'}
    assert report_status(store,job)==expected
    generation=freeze_report(store,job)
    delivery,bytes_to_send=claim(store,job,generation,'xjup_test_logs')
    assert bytes_to_send is None and delivery['state']=='unknown' and delivery['code']==expected['code']
    assert report_status(store,job)==expected and store.get('log_delivery:'+job)==old
