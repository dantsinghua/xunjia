"""A single reviewed intermediate release can carry its original handoff receipt."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import repair_qidian_session as cli
from server.negotiation.application_store import ApplicationStore
from server.qidian_session_repair import Case, CONTRACT, Hold, INTERMEDIATE_BUILD, sha

BASE = cli.HANDOFF_BASE
PATCH = 'a' * 64


def write_json(path, value):
    path.write_text(json.dumps(value))


def installed(parent, name, build, previous=None, rollback=()):
    path = parent / name
    (path/'app').mkdir(parents=True)
    write_json(path/'app/VERSION.json', {'build_id':build, 'rollback_compatible_builds':list(rollback)})
    write_json(path/'RELEASE.json', {'build_id':build, 'release_id':name, 'previous':str(previous) if previous else None,
                                     'payload':{}})
    return path


def change(path, **updates):
    write_json(path, {**json.loads(path.read_bytes()), **updates})


@pytest.fixture
def site(tmp_path,monkeypatch):
    releases = tmp_path/'releases'
    anchor = installed(releases,'approved-base',BASE)
    bridge = installed(releases,'intermediate',INTERMEDIATE_BUILD,anchor,[BASE])
    head = installed(releases,'patch',PATCH,bridge,[INTERMEDIATE_BUILD])
    (tmp_path/'current').symlink_to(head, target_is_directory=True)
    (tmp_path/'app').symlink_to('current/app', target_is_directory=True)
    monkeypatch.setattr(cli,'PREFIX',tmp_path)
    monkeypatch.setattr(cli,'APP',head/'app')
    return SimpleNamespace(anchor=anchor, bridge=bridge, head=head, case=SimpleNamespace(prior_build=BASE))


def test_only_the_installed_middle_release_authorizes_its_receipt(site):
    build, meta = cli.release(site.case)
    assert build == PATCH and meta['receipt_predecessor'] == INTERMEDIATE_BUILD
    assert meta['handoff_release_paths'] == (site.head,site.bridge,site.anchor)
    change(site.head/'RELEASE.json', previous=str(site.anchor), receipt_predecessor=INTERMEDIATE_BUILD)
    change(site.head/'app/VERSION.json', rollback_compatible_builds=[BASE, INTERMEDIATE_BUILD])
    assert cli.release(site.case)[1]['receipt_predecessor'] is None


@pytest.mark.parametrize('fault', [
    'current-unsupported', 'middle-unsupported', 'middle-wrong-version', 'anchor-wrong-version',
    'anchor-version-missing', 'unregistered-middle', 'missing-middle', 'self-cycle', 'middle-cycle',
    'anchor-cycle', 'previous-link', 'external-predecessor', 'wrong-release-id', 'string-rollback',
])
def test_each_physical_link_and_rollback_declaration_is_required(site,tmp_path,fault):
    head, mid, base = site.head, site.bridge, site.anchor
    if fault=='current-unsupported':
        change(head/'app/VERSION.json',rollback_compatible_builds=[BASE])
    elif fault=='middle-unsupported':
        change(mid/'app/VERSION.json',rollback_compatible_builds=[PATCH])
    elif fault=='middle-wrong-version':
        change(mid/'app/VERSION.json',build_id=PATCH)
    elif fault=='anchor-wrong-version':
        change(base/'app/VERSION.json',build_id=PATCH)
    elif fault=='anchor-version-missing':
        (base/'app/VERSION.json').unlink()
    elif fault=='unregistered-middle':
        change(mid/'RELEASE.json',build_id='c'*64)
        change(mid/'app/VERSION.json',build_id='c'*64)
        change(head/'app/VERSION.json',rollback_compatible_builds=['c'*64,BASE])
    elif fault=='missing-middle':
        change(head/'RELEASE.json',previous=str(mid.parent/'missing'))
    elif fault=='self-cycle':
        change(head/'RELEASE.json',previous=str(head))
    elif fault=='middle-cycle':
        change(mid/'RELEASE.json',previous=str(head))
    elif fault=='anchor-cycle':
        change(base/'RELEASE.json',previous=str(mid))
    elif fault=='previous-link':
        alias=mid.parent/'alias'
        alias.symlink_to(mid,target_is_directory=True)
        change(head/'RELEASE.json',previous=str(alias))
    elif fault=='external-predecessor':
        other=installed(tmp_path/'elsewhere','other',BASE)
        change(mid/'RELEASE.json',previous=str(other))
    elif fault=='wrong-release-id':
        change(mid/'RELEASE.json',release_id='elsewhere')
    elif fault=='string-rollback':
        change(mid/'app/VERSION.json',rollback_compatible_builds=BASE)
    with pytest.raises(Hold):
        cli.release(site.case)


@pytest.fixture
def workspace(tmp_path):
    case=Case('synthetic','qa-owner','qa-uid','qa-workbench',BASE,3,sha('1'*32),9,sha('physical'),
              'retired-source','c'*64,'d'*64)
    store=ApplicationStore('sqlite:///'+str(tmp_path/'business.db'),initialize=True)
    store.bind_account(case.owner,case.uid,case.workbench)
    prefs=dict(relay_contract=CONTRACT,relay_institution_id='2'*32,relay_wire_epoch='3'*32,
               context_id='1'*32,context_version=3,context_ready=False,relay_key_confirmation_pending=True)
    with store.db.transaction() as tx:
        tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs),case.owner))
    yield store,case
    store.db.close()


def test_new_prepare_uses_current_build_and_old_prepare_reuses_exact_receipt(site,workspace):
    store,case=workspace
    build,meta=cli.release(site.case)
    def accepted(*_):
        return case.local_retirement_sha256,'f'*64
    with store.db.transaction() as tx:
        assert case.prepare(tx,INTERMEDIATE_BUILD,accepted)=='WAITING_FOR_COLLECTOR'
    with store.db.transaction() as tx:
        saved=case.read(tx)
        with pytest.raises(Hold,match='OPERATION_NO_LONGER_CURRENT'):
            case.observe(tx,build)
        seen=case.observe(tx,build,receipt_predecessor=meta['receipt_predecessor'])
        assert seen['status']=='WAITING_FOR_COLLECTOR'
        def unexpected(*_):
            pytest.fail('a completed preparation must not issue a new challenge')
        assert case.prepare(tx,build,unexpected,receipt_predecessor=meta['receipt_predecessor'])=='WAITING_FOR_COLLECTOR'
        assert case.read(tx)==saved
        row,p,_,receipt=saved
        for replacement in ({'desktop_sha256':''},{'source_sha256':'e'*64},{'target_build':BASE},{'binding_version':99}):
            with pytest.raises(Hold,match='OPERATION_NO_LONGER_CURRENT'):
                case.receipt_state(row,p,{**receipt,**replacement},build,receipt_predecessor=meta['receipt_predecessor'])
        with pytest.raises(Hold,match='OPERATION_NO_LONGER_CURRENT'):
            case.receipt_state(row,{**p,'relay_wire_epoch':'9'*32},receipt,build,receipt_predecessor=meta['receipt_predecessor'])
        assert tx.execute('SELECT COUNT(*) FROM xj2_command').fetchone()[0]==0
        assert tx.execute('SELECT COUNT(*) FROM xj2_audit').fetchone()[0]==1


def test_first_prepare_after_upgrade_records_actual_current_build(site,workspace):
    store,case=workspace
    build,meta=cli.release(site.case)
    with store.db.transaction() as tx:
        assert case.prepare(tx,build,lambda *_:(case.local_retirement_sha256,'f'*64),
                            receipt_predecessor=meta['receipt_predecessor'])=='WAITING_FOR_COLLECTOR'
        row,p,sending,receipt=case.read(tx)
        assert receipt['target_build']==build and not sending
        assert p['context_version']==case.physical_version+1 and p['context_ready'] is False
