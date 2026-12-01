"""Isolated regressions for signed reinstall, verified restore and crash recovery."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/'deploy'))
import backup_evidence
import control_bootstrap
import fresh_install
from common import DeployError
from release_signature import sign_bundle, trust_anchor


def test_existing_anchor_is_verified_and_stays_at_live_path(tmp_path):
    prefix=tmp_path/'live';isolated=tmp_path/'isolated';bundle=tmp_path/'target'
    for directory in (prefix/'config',bundle/'config',isolated):directory.mkdir(parents=True)
    key=Ed25519PrivateKey.generate()
    anchor=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    (prefix/'config/release-signing.pub').write_bytes(anchor)
    (bundle/'SHA256SUMS.txt').write_bytes(b'synthetic snapshot')
    with pytest.raises(DeployError,match='BUNDLE_SIGNATURE_REQUIRED'):
        fresh_install.verified_site_anchor(bundle,prefix)
    sign_bundle(bundle,key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    approved=fresh_install.verified_site_anchor(bundle,prefix)
    assert approved==anchor
    (prefix/'old-state').write_text('preserved')
    fresh_install.isolate_prefix(prefix,isolated,approved)
    assert trust_anchor(prefix)==anchor
    assert (isolated/'old-state').read_text()=='preserved'


def test_restart_restores_bootstrap_before_marking_recovered(tmp_path,monkeypatch):
    root=tmp_path/'control';(root/'bootstrap-previous').mkdir(parents=True)
    before,after=b'old bootstrap',b'partly activated bootstrap'
    digest=lambda data:hashlib.sha256(data).hexdigest()
    path=root/'bootstrap.py';path.write_bytes(after)
    (root/'bootstrap-previous'/digest(before)).write_bytes(before)
    changes=[{'path':path.name,'before':digest(before),'after':digest(after)}]
    record={'phase':'PREPARED','bootstrap':changes,'previous':'','owner':{},'job_id':''}
    journal=root/'activation.json';journal.write_text(json.dumps(record))
    monkeypatch.setattr(control_bootstrap,'restore_pointer',lambda prefix,record:None)
    assert control_bootstrap.recover_activation(tmp_path,record)
    assert path.read_bytes()==before and json.loads(journal.read_bytes())['phase']=='ROLLED_BACK'
    path.write_bytes(b'independent local edit')
    journal.write_text(json.dumps(record))
    with pytest.raises(DeployError,match='NO_OVERWRITE'):
        control_bootstrap.recover_activation(tmp_path,record)
    assert path.read_bytes()==b'independent local edit' and json.loads(journal.read_bytes())['phase']=='RECOVERY_REQUIRED'


def test_backup_requires_verified_artifact_target_and_restore(tmp_path,monkeypatch):
    db=tmp_path/'snapshot';db.write_bytes(b'verified snapshot')
    receipt=db.with_name(db.name+'.restore.json')
    target={'host':'lab-a','port':3307,'database':'xunjia_business'}
    record={'version':1,'source':target,'restored_to':{**target,'host':'lab-b'},'result':'RESTORE_VERIFIED',
            'backup_completed_at':time.time()-3,'restore_verified_at':time.time()-1,
            'bytes':db.stat().st_size,'sha256':hashlib.sha256(db.read_bytes()).hexdigest()}
    call=lambda:backup_evidence.verified_backup(db,**target)
    with pytest.raises(ValueError,match='BACKUP_RESTORE_PROOF_INVALID'):
        call()
    receipt.write_text(json.dumps(record));receipt.chmod(0o600)
    original=backup_evidence.os.fstat
    def trusted(fd):
        st=original(fd)
        return SimpleNamespace(st_uid=0,st_size=st.st_size,st_mode=st.st_mode,st_ctime_ns=st.st_ctime_ns)
    monkeypatch.setattr(backup_evidence.os,'fstat',trusted)
    assert call()['sha256']==record['sha256']
    for different in ({'source':{**target,'port':3306}},{'restored_to':target},{'result':'unchecked'},
                      {'restore_verified_at':0},{'sha256':'a'*64}):
        receipt.write_text(json.dumps({**record,**different}))
        with pytest.raises(ValueError,match='BACKUP_RESTORE_PROOF_INVALID'):
            call()


def test_transition_does_not_relaunch_legacy_root_on_recovery(tmp_path):
    from manager import Manager
    service=SimpleNamespace(stop=lambda:None)
    mgr=Manager(tmp_path/'target',tmp_path/'prefix',service)
    txn={'id':'test','service_touched':True,'active_before':True,'phase':'SERVICE_PRIVILEGE_MIGRATING',
         'operation':'install','business_user_transition':True}
    with pytest.raises(DeployError,match='RECOVERY_REQUIRED'):
        mgr.restore(txn)
    saved=json.loads(mgr.txn_path('test').read_bytes())
    assert saved['phase']=='RECOVERY_REQUIRED' and saved['recovery_code']=='LEGACY_ROOT_RESTART_FORBIDDEN'


def test_migration_requires_approved_version_before_automatic_restart(tmp_path):
    from manager import Manager
    service=SimpleNamespace(stop=lambda:None)
    mgr=Manager(tmp_path/'target',tmp_path/'prefix',service)
    txn={'id':'migration','service_touched':True,'active_before':True,'phase':'DATABASE_MIGRATING',
         'operation':'install','schema_migration':{'previous_build':'old','rollback_verified':False}}
    with pytest.raises(DeployError,match='RECOVERY_REQUIRED'):
        mgr.restore(txn)
    assert json.loads(mgr.txn_path('migration').read_bytes())['recovery_code']=='MIGRATED_DATABASE_ROLLBACK_UNPROVEN'


def test_old_supervisor_cannot_recover_a_partially_replaced_bootstrap(tmp_path,monkeypatch):
    import install_upgrade_control as deploy
    import upgrade_supervisor
    calls=[]
    unit=tmp_path/deploy.UNIT
    running={'Id':deploy.UNIT,'FragmentPath':str(unit),'ActiveState':'active'}
    quiet={**running,'ActiveState':'inactive'}
    states=iter([running,quiet])
    monkeypatch.setattr(upgrade_supervisor,'unit_status',lambda name:next(states))
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda name,value:value==quiet)
    monkeypatch.setattr(deploy,'run',lambda args,timeout:calls.append(args))
    deploy.quiesce_old_supervisor(tmp_path,unit)
    assert calls[0][0]=='/usr/bin/systemd-run' and str(tmp_path/'activation.lock') in calls[0]
    assert calls[0][-2:]==['start',deploy.UNIT]
    assert calls[1]==['/usr/bin/systemctl','stop',deploy.UNIT]


def test_in_place_ownership_plan_covers_default_connection_and_credentials(tmp_path):
    from business_access import institution_files
    state=tmp_path/'state';state.mkdir()
    for name in ('auth.yaml','cert.pem','key.pem'):
        (state/name).write_text('fixture')
    config=state/'institution-connection.json'
    config.write_text(json.dumps({'auth_file':'auth.yaml','client_cert_file':'cert.pem','client_key_file':'key.pem'}))
    assert set(institution_files(tmp_path,{}))=={config,state/'auth.yaml',state/'cert.pem',state/'key.pem'}
    (state/'upgrade').mkdir()
    (state/'upgrade/secret').write_text('fixture')
    config.write_text(json.dumps({'auth_file':'upgrade/secret'}))
    with pytest.raises(ValueError,match='BUSINESS_INSTITUTION_PATH_UNSAFE'):
        list(institution_files(tmp_path,{}))
