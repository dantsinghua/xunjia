from pathlib import Path
import hashlib
import shutil

import pytest

from deploy import control_contract, mount_xunjia as mount

SNIPPETS = Path(__file__).resolve().parents[2] / 'deploy'


def site_config(tmp_path):
    directory = tmp_path / 'nginx'
    conf = directory / 'conf.d'
    conf.mkdir(parents=True)
    (directory / 'nginx.conf').write_text('http {\ninclude '+str(conf/'*.conf')+';\n}\n')
    site = conf/'njcb.conf'
    site.write_text('server {\nlisten 80;\nserver_name portal.example;\n'
                    'location / { proxy_pass http://127.0.0.1:8000; }\n}\n')
    return directory,site


def test_configured_business_and_control_upstreams_are_separate(tmp_path):
    directory, site = site_config(tmp_path)
    backups = tmp_path/'install/state/nginx-mount'
    original = site.read_bytes()
    observe = lambda _phase: None
    runner = lambda _operation: None
    for host, port in [('192.0.2.11',29999),('::',24444),('0.0.0.0',18770)]:
        backend = mount.backend_url({'XUNJIA_HOST':host,'XUNJIA_PORT':str(port)})
        root = mount.apply(directory,SNIPPETS,backups,runner,observe,backend=backend)
        assert Path(root['backup']).parent == backups
        locations = (directory/'xunjia-locations.conf').read_bytes()
        assert locations.count(('proxy_pass '+backend+'/;').encode()) == 2
        assert b'proxy_pass http://127.0.0.1:18771/api/system/upgrade;' in locations
        include = ('\n    include '+str(directory/'xunjia-locations.conf')+';').encode()
        assert site.read_bytes().replace(include,b'') == original
        assert mount.portal_host(site.read_bytes()) == 'portal.example'
    # An unrecorded edit must not be replaced during the next endpoint change.
    with (directory/'xunjia-locations.conf').open('ab') as out:
        out.write(b'\n# operator edit\n')
    with pytest.raises(mount.MountError,match='EXISTING_XUNJIA_SNIPPET_DIFFERS'):
        mount.plan(directory,SNIPPETS,backend='http://127.0.0.1:23456',backup_root=backups)


def test_portal_is_checked_using_its_own_stable_asset(monkeypatch):
    responses = {'/':b'<script src="/assets/app-123.js?v=2"></script>first',
                 '/assets/app-123.js?v=2':b'public static content'}
    root_reads = 0
    def read(path, host):
        nonlocal root_reads
        body = responses[path]
        if path == "/":
            root_reads += 1
            body = body.replace(b'first', b"Portal time " + str(root_reads).encode("ascii"))
        return 200, body

    monkeypatch.setattr(mount,'http_read',read)
    _, assets = mount.portal_identity('portal.example')
    assert root_reads == 2 and assets.changing
    assert set(assets.assets)=={'/assets/app-123.js?v=2'}
    mount.verify_portal('portal.example',assets)
    responses['/assets/app-123.js?v=2'] = b'another deployment'
    with pytest.raises(mount.MountError,match='SOUTH_BANK_ASSET_CHANGED'):
        mount.verify_portal('portal.example',assets)
    responses['/'] = b'<html>different entry</html>'
    with pytest.raises(mount.MountError,match='SOUTH_BANK_ROOT_CHANGED'):
        mount.verify_portal('portal.example',assets)


def test_unchanged_frozen_restore_helper_binds_install_and_release_checks(tmp_path):
    name = 'mount_xunjia.py'
    old, updated = tmp_path/'old', tmp_path/'updated'
    for root in (old,updated):
        deploy=root/'deploy';deploy.mkdir(parents=True)
        (deploy/'install_upgrade_control.py').touch()
        (root/'requirements.lock').write_bytes(b'synthetic')
        for frozen in control_contract.FROZEN.values():
            src=SNIPPETS/('mount_bootstrap.py' if frozen==name else frozen)
            shutil.copyfile(src,deploy/frozen)
    shutil.copyfile(SNIPPETS/'mount_bootstrap.py',old/'deploy/mount_bootstrap.py')
    shutil.copyfile(SNIPPETS/name,updated/'deploy'/name)
    shutil.copyfile(SNIPPETS/'mount_bootstrap.py',updated/'deploy/mount_bootstrap.py')
    pinned=control_contract.bootstrap_source(updated,name)
    assert pinned.name=='mount_bootstrap.py'
    assert hashlib.sha256(pinned.read_bytes()).hexdigest()==control_contract.MOUNT_SHA256
    assert control_contract.check_baseline(old,updated)['compatible']
    installed=tmp_path/'prefix/control/bootstrap_lib'/name;installed.parent.mkdir(parents=True)
    shutil.copyfile(pinned,installed)
    assert control_contract.check_installed(updated,tmp_path/'prefix')['compatible']
    pinned.write_text('modified')
    for action in (lambda:control_contract.check_baseline(old,updated),
                   lambda:control_contract.check_installed(updated,tmp_path/'prefix')):
        with pytest.raises(ValueError,match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
            action()


def test_shared_stylesheet_cannot_identify_a_replaced_portal(monkeypatch):
    from deploy import mount_xunjia as mount
    import pytest
    link=b'<link rel="stylesheet" href="/common.css">'
    body=[link+b'<h1>Original portal</h1>']
    def read(path,host):
        return (200,body[0] if path=='/' else b'.primary {}')
    monkeypatch.setattr(mount,'http_read',read)
    _,proof=mount.portal_identity('test.local')
    mount.verify_portal('test.local',proof)
    body[0]=link+b'<h1>Replacement portal</h1>'
    with pytest.raises(mount.MountError,match='SOUTH_BANK_ROOT_CHANGED'):
        mount.verify_portal('test.local',proof)
