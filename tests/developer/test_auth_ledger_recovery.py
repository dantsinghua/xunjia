"""Authentication records remain authoritative across partial disk faults and two writers."""
import concurrent.futures
import hashlib
import json
import multiprocessing
import os

import pytest

from server.auth import AuthConfig, AuthError, AuthLedgerUnavailable, AuthService, AuthUser, initialize_new_state


def settings(root):
    return AuthConfig(sso_secret='portal-test',session_secret='a'*48,state_dir=str(root))


def record(service, suffix):
    return service._ledger.claim('jti:'+suffix,service.config.clock()+120)


@pytest.mark.parametrize('fault',['unlink','invalid-json','valid-stale'])
def test_authenticated_mirror_preserves_revocation_and_redemption(tmp_path,fault):
    auth=AuthService(settings(tmp_path))
    old=auth.issue_token(AuthUser('qa','qa'))
    ts=str(int(auth.config.clock()))
    proof={'userName':'qa','nickName':'qa','ts':ts,
           'sign':hashlib.md5(f'qa|qa|{ts}|portal-test'.encode()).hexdigest()}
    auth.verify_sso(proof)
    assert auth.revoke_token(old)
    main=tmp_path/'auth/session-ledger.json'
    committed=main.read_bytes()
    if fault=='unlink':main.unlink()
    elif fault=='invalid-json':main.write_text('{')
    else:main.write_text('{}')
    restarted=AuthService(settings(tmp_path))
    assert restarted.verify_token(old) is None and main.read_bytes()==committed
    with pytest.raises(AuthError):restarted.verify_sso(proof)


@pytest.mark.parametrize('fault',['stale-both','stale-trio','bad-seal','wide-mode','symlink','hardlink'])
def test_untrusted_material_never_resets_or_grants(tmp_path,fault):
    auth=AuthService(settings(tmp_path))
    directory=tmp_path/'auth';main=directory/'session-ledger.json'
    backup=directory/'session-ledger.mirror';head=directory/'session-ledger.head'
    stale=main.read_bytes();old_head=head.read_bytes();assert record(auth,'1'*32)
    if fault=='stale-both':main.write_bytes(stale);backup.write_bytes(stale)
    elif fault=='stale-trio':main.write_bytes(stale);backup.write_bytes(stale);head.write_bytes(old_head)
    elif fault=='bad-seal':(directory/'session-ledger.lock').write_bytes(b'unreadable')
    elif fault=='wide-mode':main.chmod(0o644)
    elif fault=='symlink':main.unlink();main.symlink_to(backup)
    else:main.unlink();os.link(backup,main)
    with pytest.raises(AuthLedgerUnavailable):auth.check_ledger()
    with pytest.raises(AuthLedgerUnavailable):AuthService(settings(tmp_path))
    with pytest.raises(AuthLedgerUnavailable):auth.issue_token(AuthUser('qa','qa'))


@pytest.mark.parametrize('interrupted_at',['session-ledger.mirror','session-ledger.head','session-ledger.json'])
def test_interrupted_claim_keeps_every_previously_confirmed_record(tmp_path,monkeypatch,interrupted_at):
    auth=AuthService(settings(tmp_path))
    assert record(auth,'2'*32)
    write=auth._ledger._write
    def cut(directory,name,data):
        if name==interrupted_at:raise OSError('injected interruption')
        return write(directory,name,data)
    monkeypatch.setattr(auth._ledger,'_write',cut)
    with pytest.raises(AuthLedgerUnavailable):record(auth,'3'*32)
    again=AuthService(settings(tmp_path))
    assert again._ledger.contains('jti:'+'2'*32)
    assert again._ledger.contains('jti:'+'3'*32)==(interrupted_at=='session-ledger.json')


def _claim_once(root):
    return record(AuthService(settings(root)),'4'*32)


def test_two_processes_cannot_redeem_once_twice(tmp_path):
    initialize_new_state(tmp_path)
    with concurrent.futures.ProcessPoolExecutor(max_workers=4,mp_context=multiprocessing.get_context('spawn')) as pool:
        assert sorted(pool.map(_claim_once,[tmp_path]*8))==[False]*7+[True]


def test_visible_managed_install_requires_explicit_provision_and_refuses_lost_state(tmp_path):
    (tmp_path/'config').mkdir();(tmp_path/'config/xunjia.env').touch()
    (tmp_path/'current').mkdir();state=tmp_path/'state';state.mkdir()
    cfg=settings(state)
    with pytest.raises(AuthLedgerUnavailable):AuthService(cfg)
    initialize_new_state(state)
    auth=AuthService(cfg)
    assert record(auth,'5'*32)
    with pytest.raises(AuthLedgerUnavailable):initialize_new_state(state)
    (state/'auth').rename(tmp_path/'preserved-before-disk-loss')
    with pytest.raises(AuthLedgerUnavailable):auth.check_ledger()
    with pytest.raises(AuthLedgerUnavailable):AuthService(cfg)
    assert not list((state/'auth').glob('session-ledger.*'))


def test_legacy_plain_ledger_migrates_in_place_and_retains_later_old_writer(tmp_path):
    cfg=settings(tmp_path);folder=tmp_path/'auth';folder.mkdir(mode=0o700)
    primary=folder/'session-ledger.json';lock=folder/'session-ledger.lock'
    lock.touch(mode=0o600);primary.touch(mode=0o600)
    k1,k2=('jti:'+x*32 for x in ('6','7'));expiry=cfg.clock()+100
    primary.write_text(json.dumps({k1:expiry}))
    service=AuthService(cfg)
    assert service._ledger.contains(k1)
    # An old writer uses the shared lock and updates only the legacy JSON.
    import fcntl
    with lock.open('rb') as fd:
        fcntl.flock(fd,fcntl.LOCK_EX)
        primary.write_text(json.dumps({k2:expiry}))
    assert service._ledger.contains(k1) and service._ledger.contains(k2)
    primary.unlink()
    assert AuthService(cfg)._ledger.contains(k2)


def test_managed_control_first_and_rollback_cannot_restore_over_legacy_writer(tmp_path):
    root=tmp_path/'state';root.mkdir();initialize_new_state(root)
    cfg=settings(root)
    ctl=AuthService(cfg,managed=True,role='control')
    assert record(ctl,'8'*32)
    main=root/'auth/session-ledger.json'
    original=main.read_bytes()
    main.unlink()
    with pytest.raises(AuthLedgerUnavailable):ctl.check_ledger()
    assert not main.exists()
    main.write_bytes(original);main.chmod(0o600)
    app=AuthService(cfg,managed=True,role='business')
    ctl.check_ledger()
    assert record(app,'9'*32)
    main.unlink()
    assert ctl._ledger.contains('jti:'+'9'*32)
    # Returning to a version lacking writer registration invalidates certification.
    app._ledger._witness.close()
    original=main.read_bytes()
    legacy=json.loads(original);legacy['jti:'+'a'*32]=cfg.clock()+90
    main.write_text(json.dumps(legacy))
    assert ctl._ledger.contains('jti:'+'a'*32)
    main.unlink()
    with pytest.raises(AuthLedgerUnavailable):ctl.check_ledger()
    # The new business process cannot certify a missing primary after the gap.
    with pytest.raises(AuthLedgerUnavailable):AuthService(cfg,managed=True,role='business')
    assert not main.exists()


def test_managed_primary_lost_after_unobserved_successful_legacy_claim(tmp_path):
    initialize_new_state(tmp_path)
    cfg=settings(tmp_path)
    control=AuthService(cfg,managed=True,role='control')
    business=AuthService(cfg,managed=True,role='business')
    assert record(control,'b'*32)
    business._ledger._witness.close()
    primary=tmp_path/'auth/session-ledger.json'
    old=json.loads(primary.read_bytes());old['jti:'+'c'*32]=cfg.clock()+120
    primary.write_text(json.dumps(old))
    primary.unlink()  # A legacy acknowledged write never reached the new mirror.
    with pytest.raises(AuthLedgerUnavailable):control.check_ledger()
    assert not primary.exists()
    later=AuthService(cfg,managed=True,allow_degraded=True,role='business')
    with pytest.raises(AuthLedgerUnavailable):later.check_ledger()
    assert not primary.exists()

@pytest.mark.parametrize('damage',['missing','corrupt'])
def test_lock_commit_repairs_untrusted_detachable_head(tmp_path,damage):
    auth=AuthService(settings(tmp_path))
    assert record(auth,'d'*32)
    head=tmp_path/'auth/session-ledger.head';previous=head.read_bytes()
    if damage=='missing':head.unlink()
    else:head.write_text('{}')
    assert AuthService(settings(tmp_path))._ledger.contains('jti:'+'d'*32)
    assert head.read_bytes()==previous


def test_business_and_control_auth_fail_closed_and_keep_liveness(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from deploy import upgrade_daemon
    from server.app import create_app
    from server.transports import TransportRouter

    prefix=tmp_path/'site';state=prefix/'state';config=prefix/'config'
    config.mkdir(parents=True);state.mkdir()
    (prefix/'VERSION.json').write_text(json.dumps({'build_id':'0'*64}))
    monkeypatch.setattr(upgrade_daemon,'ROOT',prefix)
    cfg=settings(state)
    env=config/'xunjia.env'
    env.write_text(f'XUNJIA_AUTH_SECRET={cfg.session_secret}\nXUNJIA_SSO_SECRET={cfg.sso_secret}\nXUNJIA_STATE_DIR={state}\n')
    env.chmod(0o600)
    monkeypatch.setenv('XUNJIA_STATE_DIR',str(state))
    auth=AuthService(cfg);headers={'Authorization':'Bearer '+auth.issue_token(AuthUser('qa','qa'))}
    web=TestClient(create_app(database_url='sqlite:///'+str(prefix/'business.db'),transport=TransportRouter({}),
                             auth_config=cfg,enable_background=False))
    control=TestClient(upgrade_daemon.create_app(prefix,background=False))
    assert web.get('/api/auth/me',headers=headers).status_code==200
    main=state/'auth/session-ledger.json';main.chmod(0o644)
    assert web.get('/api/health/live').status_code==200
    ready=web.get('/api/health/ready')
    assert ready.status_code==503 and AuthLedgerUnavailable.code in ready.json()['data']['reasons']
    assert control.get('/health').status_code==503
    for client,path,method in ((web,'/api/auth/me','get'),(web,'/api/auth/business-sso','post'),
                                (web,'/api/auth/logout','post'),(control,'/api/system/upgrade','get'),
                                (control,'/api/auth/sso','post'),(control,'/api/system/upgrade/session/logout','post')):
        response=client.request(method,path,headers=headers,json={})
        assert response.status_code==401 and response.json()['code']==AuthLedgerUnavailable.code
    main.chmod(0o600)
    assert web.get('/api/auth/me',headers=headers).status_code==200
    response=web.get('/api/auth/me')
    assert response.status_code==401 and response.json().get('code')!=AuthLedgerUnavailable.code


def test_replacing_existing_prefix_preserves_original_claims(tmp_path):
    from deploy.business_access import carry_fresh_auth

    original=tmp_path/'previous';next_site=tmp_path/'replacement'
    previous=original/'state';new=next_site/'state'
    previous.mkdir(parents=True);(new/'auth').mkdir(mode=0o700,parents=True)
    cfg=settings(previous);auth=AuthService(cfg)
    token=auth.issue_token(AuthUser('qa','qa'));assert auth.revoke_token(token)
    baseline={p.name:p.read_bytes() for p in (previous/'auth').iterdir()}
    carry_fresh_auth(original,next_site)
    restored=AuthService(settings(new),managed=True)
    assert restored.verify_token(token) is None
    assert baseline=={p.name:p.read_bytes() for p in (previous/'auth').iterdir()}
    with pytest.raises(ValueError,match='DESTINATION_INVALID'):carry_fresh_auth(original,next_site)
    (previous/'auth/session-ledger.json').unlink()
    with pytest.raises(ValueError,match='MIGRATION_REQUIRED'):carry_fresh_auth(original,next_site)


def test_storage_alert_is_limited_and_contains_no_request_or_identity(tmp_path,caplog,monkeypatch):
    from server import auth as mod
    monkeypatch.setattr(mod,'_alert_times',{})
    svc=AuthService(settings(tmp_path))
    (tmp_path/'auth/session-ledger.json').chmod(0o644)
    for _ in range(10):
        with pytest.raises(AuthLedgerUnavailable):svc.check_ledger()
    assert [r.getMessage() for r in caplog.records if r.name=='server.auth']==[AuthLedgerUnavailable.code]
