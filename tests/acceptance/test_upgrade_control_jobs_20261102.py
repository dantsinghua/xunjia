"""Durable queue/schedule/signature gates; real SQLite, Ed25519 and capsule materialization."""
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from deploy import build_incremental as builder
from deploy import remote_upgrade as worker
from relay import upgrade_package as package
from server.upgrade_control import UpgradeControl,UpgradeStore
from server.upgrade_automation import tick,schedule
from tests.acceptance.test_remote_upgrade_20261030 import (
    signing,installation,job,private_file,DownloadGateway,worker_gateway,signed,members,archive,
)
from tests.release.test_incremental_capsule import sample,seal,write,load

ROOT=Path(__file__).resolve().parents[2]
BASELINES=(
 '5eab3189d0fe54510deef4cf560aa6bec726b53942a0b85c5b1a5e1a55152703',
 '404a02b31e9dd429134deb31242c50b13cfdd05853e6724905b20606fff45353',
 'ff0d47e83f092c22da96e743c006f15eb14818a4345d02c80ed11bb5fdf7171e')


@pytest.mark.parametrize('index',range(3))
def test_signed_synthetic_three_baselines_materialize_same_control_payload(tmp_path,signing,index):
    # Exact contract build IDs, synthetic contents: not the real delivery artifact.
    bases=[sample(tmp_path/f'base-{i}',build,f'old synthetic source {i}\n') for i,build in enumerate(BASELINES)]
    target=sample(tmp_path/'target','b'*64,'target synthetic source\n')
    for name in ('install_upgrade_control.py','upgrade_daemon.py','control_bootstrap.py','upgrade-recovery.html','mount_bootstrap.py'):
        write(target,'deploy/'+name,(ROOT/'deploy'/name).read_bytes())
    seal(target,'b'*64);script=tmp_path/'synthetic-upgrade.py'
    builder.build(bases,target,script)
    blob=package.build_package(script.read_bytes(),signing.private,'synthetic-bank')
    manifest,source=package.verify_package(blob,signing.public,'synthetic-bank',BASELINES[index])
    assert set(manifest['base_builds'])==set(BASELINES) and source==script.read_bytes()
    capsule=load(script);assert capsule.CAPSULE['independent_upgrade_control'] is True
    result=capsule.materialize(bases[index])
    assert (result/'deploy/upgrade-recovery.html').read_bytes()==(ROOT/'deploy/upgrade-recovery.html').read_bytes()
    assert capsule.verify_tree(result,'b'*64,capsule.CAPSULE['manifest_sha256'])
    with pytest.raises(package.UpgradePackageError,match='BASE_NOT_SUPPORTED'):
        package.verify_package(blob,signing.public,'synthetic-bank','d'*64)


def test_control_capsule_without_fixed_bootstrap_is_rejected_before_output(tmp_path):
    base=sample(tmp_path/'base',BASELINES[0],'old synthetic source\n')
    target=sample(tmp_path/'target','b'*64,'new synthetic source\n')
    for name in ('install_upgrade_control.py','upgrade_daemon.py','upgrade-recovery.html','mount_bootstrap.py'):
        write(target,'deploy/'+name,(ROOT/'deploy'/name).read_bytes())
    (target/'deploy/control_bootstrap.py').unlink()
    seal(target,'b'*64);output=tmp_path/'must-not-exist.py'
    with pytest.raises(builder.runtime.IncrementalError,match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        builder.build([base],target,output)
    assert not output.exists()


@pytest.mark.parametrize('pending',[2,3,50])
def test_multiple_pending_packages_are_rejected_before_consumption(installation,monkeypatch,pending):
    identity=job(installation);gateway=DownloadGateway(b'never-download',count=pending)
    worker_gateway(monkeypatch,gateway)
    monkeypatch.setattr(worker,'apply_capsule',lambda *a,**k:pytest.fail('No capsule execution allowed'))
    worker.run(installation.prefix,identity)
    assert gateway.downloads==0
    result=installation.store.latest()
    assert result['state']=='failed' and result['code']=='UPGRADE_MULTIPLE_PENDING_PACKAGES'
    assert not (installation.store.root/'jobs'/identity/'package.zip').exists()


@pytest.mark.parametrize('enabled',[None,False,True])
def test_reconstructed_controller_preserves_explicit_schedule_and_evening_default(installation,monkeypatch,enabled):
    if enabled is None:
        # The default job has its own identity and still requires channel admission.
        channel = installation.prefix / 'config/upgrade-channel.json'
        settings = json.loads(channel.read_text())
        settings['operators'] = list(dict.fromkeys([*settings['operators'], 'system']))
        channel.write_text(json.dumps(settings))
    if enabled is not None:installation.store.set('schedule',{'enabled':enabled,'owner':'operator'})
    now=datetime(2026,11,3,19,1,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    calls=[]
    monkeypatch.setattr('server.upgrade_control.subprocess.run',lambda argv,**kwargs:(calls.append(argv) or SimpleNamespace(returncode=0)))
    restarted=UpgradeControl(installation.prefix)
    # Only an operator's explicit opt-in enables the midnight run; no choice means disabled.
    assert schedule(restarted.store())['enabled'] is ((enabled is not False))
    # The scheduler rechecks the wall clock after acquiring the upgrade lock.
    monkeypatch.setattr("server.upgrade_schedule.time", SimpleNamespace(time=lambda: now))
    tick(restarted,now);tick(UpgradeControl(installation.prefix),now)
    assert len(calls)==int((enabled is not False))
    with restarted.store().db() as db:
        assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0]==int((enabled is not False))
    if enabled is not False:
        assert restarted.store().get('scheduled_day')=='2026-11-03'
    else:assert restarted.store().get('scheduled_day') is None


@pytest.mark.parametrize('phase,expected',[('downloading','unknown'),('verifying','failed'),('installing','unknown')])
def test_boot_recovery_of_consumed_job_never_downloads_again(installation,monkeypatch,phase,expected):
    from deploy import upgrade_supervisor as supervisor
    identity=job(installation,phase)
    stage=installation.store.root/'jobs'/identity;stage.mkdir(parents=True)
    if phase=='installing':private_file(stage/'baseline.json',json.dumps(installation.baseline))
    monkeypatch.setattr(supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'not-found'})
    monkeypatch.setattr(supervisor,'unit_quiescent',lambda *args:True)
    calls=[];monkeypatch.setattr(worker,'stop_installer',lambda unit,prefix:calls.append((unit,prefix)))
    gateway=DownloadGateway(b'never-redownload');worker_gateway(monkeypatch,gateway)
    UpgradeControl(installation.prefix).resume()
    assert gateway.downloads==0 and installation.store.latest()['state']==expected
    UpgradeControl(installation.prefix).resume()
    if phase == 'downloading':
        closed = installation.store.latest()
        detail = json.loads(closed["result"])
        assert (closed["state"], closed["code"]) == ("failed", "UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL")
        assert (detail["phase"], detail["rollback"], detail["reconciled"], detail["code"]) == (
            "downloading", "not_needed", "download_only_no_install", "UPGRADE_INTERRUPTED_BEFORE_SWITCH")
    else:
        assert gateway.downloads==0 and installation.store.latest()['state']==expected
    # DPR02 permits bounded retries of the same known install recovery.
    assert len(calls)==2*int(phase=='installing')
    assert installation.store.latest()['id']==identity


def test_live_worker_or_operation_lock_blocks_recovery(installation,monkeypatch):
    from deploy import upgrade_supervisor as supervisor
    identity=job(installation,'installing')
    monkeypatch.setattr(supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'not-found'})
    monkeypatch.setattr(supervisor,'unit_quiescent',lambda *args:False)
    monkeypatch.setattr(worker,'recover_interrupted',lambda *args:pytest.fail('Live worker must not be recovered'))
    ctl=UpgradeControl(installation.prefix);ctl.resume()
    with installation.store.lock():ctl.resume()
    assert installation.store.latest()['state']=='installing'
