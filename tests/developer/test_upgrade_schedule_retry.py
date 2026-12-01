"""Daily upgrade retry and reconciliation boundaries. No network or service manager."""
import json
from datetime import datetime
from unittest.mock import patch

import pytest

from deploy.remote_upgrade import _defer_pending, run
from relay.file_gateway import FileGatewayError
from server.upgrade_control import UpgradeControl, UpgradeStore
from server.upgrade_schedule import ZONE, automatic_job_allowed

JOB = '7' * 32
DAY = '2026-11-30'
MIDNIGHT = datetime(2026, 11, 30, tzinfo=ZONE).timestamp()
CHANNEL = {'site_id': 'local-site', 'queue': 'xjup_offline', 'operators': ['operator']}


def seed(tmp_path, state='queued', code=''):
    store = UpgradeStore(tmp_path/'state/upgrade')
    (tmp_path/'config').mkdir()
    (tmp_path/'config/xunjia.env').write_text('')
    (tmp_path/'config/xunjia.env').chmod(0o600)
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,code,owner,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                   (JOB,state,code,'operator',MIDNIGHT,MIDNIGHT))
    return store


def auto_origin(store):
    store.set('schedule', {'enabled':True, 'owner':'operator'})
    store.set('automatic:'+JOB, {'day':DAY, 'site':CHANNEL['site_id'], 'queue':CHANNEL['queue']})


@pytest.mark.parametrize(('unit_live','partial','expected'), [
    (False,False,'failed'),(True,False,'unknown'),(False,True,'unknown')
])
def test_historical_unconfirmed_launch_fenced_before_closure(tmp_path,unit_live,partial,expected):
    store=seed(tmp_path,'unknown','UPGRADE_START_NOT_CONFIRMED')
    if partial:
        stage=store.root/'jobs'/JOB
        stage.mkdir(parents=True)
        (stage/'package.zip.partial').write_bytes(b'begun')
    control=UpgradeControl(tmp_path)
    with patch('server.upgrade_control._unit_quiescent',return_value=not unit_live):
        with store.lock():
            control._settle_download_only(store)
    job=store.job(JOB)
    assert job['state']==expected
    if expected=='failed':
        assert job['code']=='UPGRADE_LAUNCH_CLOSED_NO_DOWNLOAD'
        assert json.loads(job['result'])['reconciled']=='quiescent_before_download'
        with patch('deploy.remote_upgrade.load_channel',side_effect=AssertionError('late worker entered')):
            run(tmp_path,JOB)
        assert store.job(JOB)==job


def test_pending_retries_survive_restart_and_stop_at_budget(tmp_path):
    store=seed(tmp_path)
    err=FileGatewayError('FILE_GATEWAY_UNAVAILABLE')
    with patch('time.time',return_value=MIDNIGHT+10):
        assert not _defer_pending(store,store.job(JOB),CHANNEL,err)
        auto_origin(store)
        assert not _defer_pending(store,store.job(JOB),CHANNEL,FileGatewayError('FILE_ACCESS_DENIED',status=403))
        for attempt,delay in enumerate((15,30,60),start=1):
            reopened=UpgradeStore(store.root)
            assert _defer_pending(reopened,reopened.job(JOB),CHANNEL,err)
            retry=store.get('query_retry:'+JOB)
            assert retry['attempts']==attempt and retry['next_at']==MIDNIGHT+10+delay
        assert not _defer_pending(store,store.job(JOB),CHANNEL,err)
        assert not automatic_job_allowed(store,JOB,{**CHANNEL,'queue':'xjup_changed'},'operator')
        with patch('deploy.remote_upgrade.load_channel',side_effect=AssertionError('early worker entered')):
            run(tmp_path,JOB)
    with patch('time.time',return_value=MIDNIGHT+600):
        assert not automatic_job_allowed(store,JOB,CHANNEL,'operator')


def test_queued_resume_is_bounded_across_processes(tmp_path):
    store=seed(tmp_path)
    auto_origin(store)
    control=UpgradeControl(tmp_path)
    with patch.object(control,'_launch_job') as launch:
        for offset in (0,1,15,16,45,105,106,225):
            with patch('time.time',return_value=MIDNIGHT+offset):
                control._resume_queued(UpgradeStore(store.root),store.job(JOB),CHANNEL)
        assert launch.call_count==4
    assert store.job(JOB)['code']=='UPGRADE_LAUNCH_RETRY_EXHAUSTED'
