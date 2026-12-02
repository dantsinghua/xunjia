"""The current installer must refuse unsupported layouts before touching the service."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import control_contract, manager, mount_xunjia
from server.upgrade_control import UpgradeControl


def test_business_aliases_without_a_managed_release_are_not_moved(tmp_path,monkeypatch):
    prefix=tmp_path/'site'
    (prefix/'app').mkdir(parents=True)
    data=prefix/'app/operator-record'
    data.write_text('retained')
    ctl=manager.Manager(tmp_path/'bundle', prefix,
                        service=SimpleNamespace(validate=lambda:None,active=lambda:False))
    monkeypatch.setattr(manager,'verified_once',lambda *a:{'build_id':'b'})
    monkeypatch.setattr(manager,'check_bundle',lambda *a:{'signature':'verified'})
    monkeypatch.setattr(manager,'require_business_database',lambda *a:None)
    monkeypatch.setattr(ctl,'platform_check',lambda:'x86_64')
    monkeypatch.setattr(ctl,'candidate_config',lambda:(tmp_path/'env',{}))
    with pytest.raises(manager.DeployError,match='UNSUPPORTED_DEPLOYMENT_LAYOUT'):
        ctl.preflight()
    assert data.read_text()=='retained'
    assert not (prefix/'current').exists()


def test_controller_uses_only_its_own_worker(tmp_path):
    control=UpgradeControl(tmp_path)
    assert control.worker_paths()==(tmp_path/'control/venv/bin/python',
                                    tmp_path/'control/current/deploy/remote_upgrade.py')


def test_missing_control_helper_cannot_fall_back_to_the_application_cli(tmp_path):
    deploy=tmp_path/'deploy'
    deploy.mkdir()
    (deploy/'mount_xunjia.py').write_text('application launcher')
    with pytest.raises(ValueError,match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        control_contract.bootstrap_bytes(tmp_path,'mount_xunjia.py')
    real=Path(control_contract.__file__).parent/'mount_bootstrap.py'
    (deploy/'mount_bootstrap.py').write_bytes(real.read_bytes())
    assert hashlib.sha256(control_contract.bootstrap_bytes(tmp_path,'mount_xunjia.py')).hexdigest()==control_contract.MOUNT_SHA256


def test_mount_keeps_concurrent_edit_during_portal_check(tmp_path):
    config=tmp_path/'nginx'
    (config/'conf.d').mkdir(parents=True)
    (config/'nginx.conf').write_text(f'http {{\n include {config}/conf.d/*.conf;\n}}')
    (config/'conf.d/njcb.conf').write_text('server {\n listen 80;\n location / { proxy_pass http://127.0.0.1:8000/; }\n}')
    folder=Path(mount_xunjia.__file__).parent
    loc=config/'xunjia-locations.conf'
    def check(phase):
        if phase=='before':loc.write_text('operator edit')
    with pytest.raises(mount_xunjia.MountError,match='CONFIG_CHANGED_DURING_PREPARATION'):
        mount_xunjia.apply(config,folder,tmp_path/'backup',lambda op:None,check)
    assert loc.read_text()=='operator edit'
    assert not (config/'conf.d/xunjia-map.conf').exists()


@pytest.mark.parametrize('action',['validate','stop','start'])
def test_loaded_root_unit_is_refused_at_every_service_boundary(tmp_path,monkeypatch,action):
    svc=manager.SystemService('xunjia-agent.service',tmp_path)
    monkeypatch.setattr(manager.shutil,'which',lambda _: '/usr/bin/systemctl')
    monkeypatch.setattr(svc,'exists',lambda:True)
    calls=[]
    def show(args,**kwargs):
        calls.append(args[1])
        assert args[1]=='show'
        assert '--property=User' in args
        return 'root'
    monkeypatch.setattr(manager,'run',show)
    with pytest.raises(manager.DeployError,match='BUSINESS_SERVICE_USER_UNSUPPORTED'):
        getattr(svc,action)()
    assert calls==['show']


def test_existing_site_never_reinitializes_a_disappeared_environment(tmp_path):
    prefix=tmp_path/'site';bundle=tmp_path/'bundle'
    (prefix/'config').mkdir(parents=True)
    (bundle/'config').mkdir(parents=True)
    (bundle/'config/xunjia.env').write_text('XUNJIA_HOST=127.0.0.1\n')
    (prefix/'releases'/'A').mkdir(parents=True)
    (prefix/'current').symlink_to('releases/A',target_is_directory=True)
    ctl=manager.Manager(bundle,prefix,service=object())
    with pytest.raises(manager.DeployError,match='EXISTING_SITE_CONFIG_MISSING'):
        ctl.candidate_config()
    with pytest.raises(manager.DeployError,match='EXISTING_SITE_CONFIG_MISSING'):
        ctl.commit_config({'previous':str(prefix/'releases/A')})
    assert not (prefix/'config/xunjia.env').exists()


def test_operator_wins_race_before_initial_configuration_publish(tmp_path):
    prefix=tmp_path/'site';bundle=tmp_path/'bundle'
    (prefix/'config').mkdir(parents=True)
    (bundle/'config').mkdir(parents=True)
    env=prefix/'config/xunjia.env';env.write_text('operator')
    ctl=manager.Manager(bundle,prefix,service=object())
    with pytest.raises(manager.DeployError,match='CONFIG_CHANGED_DURING_PREPARATION'):
        ctl.commit_config({'previous':None},initialize=True)
    assert env.read_text()=='operator'


def test_signed_capsule_requires_independent_control_payload():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from relay.upgrade_package import build_package, verify_package, UpgradePackageError

    key=Ed25519PrivateKey.generate()
    signing=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
    public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    required=('remote_upgrade.py','upgrade_daemon.py','install_upgrade_control.py','control_bootstrap.py','mount_bootstrap.py')
    parts={'deploy/'+name:hashlib.sha256((Path(manager.__file__).parent/name).read_bytes()).hexdigest() for name in required}
    previous='a'*64;target='c'*64
    fields={'schema':1,'build_id':target,'baselines':{'b'*64:previous},'files':parts,'independent_upgrade_control':True}
    def program(values):return ('CAPSULE = '+repr(values)+'\nPAYLOAD = {}\n').encode()
    for change in ({'independent_upgrade_control':False},{'files':{}},):
        with pytest.raises(UpgradePackageError,match='INDEPENDENT_UPGRADE_CONTROL_REQUIRED'):
            build_package(program({**fields,**change}),signing,'test-site',now=100)
    script=program(fields)
    package=build_package(script,signing,'test-site',now=100)
    manifest,verified=verify_package(package,public,'test-site',previous,now=101)
    assert verified==script and manifest['target_build']==target


@pytest.mark.parametrize('returncode,load',[(1,''),(1,'loaded'),(0,'masked'),(4,'not-found')])
def test_start_requires_a_proven_loaded_unit(tmp_path,monkeypatch,returncode,load):
    svc=manager.SystemService('xunjia-agent.service',tmp_path)
    monkeypatch.setattr(manager.shutil,'which',lambda _: '/usr/bin/systemctl')
    calls=[]
    def read(args,**kwargs):
        calls.append(args[1])
        return SimpleNamespace(returncode=returncode,stdout=load)
    monkeypatch.setattr(manager.subprocess,'run',read)
    with pytest.raises(manager.DeployError):
        svc.start()
    assert calls==['show']
