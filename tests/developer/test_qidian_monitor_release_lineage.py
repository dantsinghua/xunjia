"""The monitoring UI upgrade may inherit only handoffs on its actual installed chain."""
import json
from types import SimpleNamespace

import pytest

from scripts import repair_qidian_session as command
from server.qidian_session_repair import (
    BASE_BUILD, INTERMEDIATE_BUILD, MONITOR_BASE_BUILD, OPERATION, Case, Hold, sha,
)

CURRENT='e'*64
BUILDS=(CURRENT,MONITOR_BASE_BUILD,INTERMEDIATE_BUILD,BASE_BUILD)


def write(path,value):
    path.write_text(json.dumps(value),encoding='utf8')


def edit(path,**changes):
    write(path,{**json.loads(path.read_bytes()),**changes})


@pytest.fixture
def lineage(tmp_path,monkeypatch):
    prefix=tmp_path/'site'
    releases=prefix/'releases'
    paths=[releases/name for name in ('monitor','b3','b5','5959')]
    for i,(path,build) in enumerate(zip(paths,BUILDS)):
        (path/'app').mkdir(parents=True)
        write(path/'RELEASE.json',{'release_id':path.name,'build_id':build,
              'previous':str(paths[i+1]) if i+1<len(paths) else None,
              'receipt_predecessor':'untrusted','handoff_release_paths':[]})
        write(path/'app/VERSION.json',{'build_id':build,'rollback_compatible_builds':list(BUILDS[i+1:i+2])})
    (prefix/'current').symlink_to(paths[0],target_is_directory=True)
    (prefix/'app').symlink_to('current/app',target_is_directory=True)
    monkeypatch.setattr(command,'PREFIX',prefix)
    monkeypatch.setattr(command,'APP',paths[0]/'app')
    return paths


def installed():
    return command.release(SimpleNamespace(prior_build=BASE_BUILD))


def test_monitor_release_proves_both_receipt_predecessors(lineage):
    build,meta=installed()
    assert build==CURRENT and meta['handoff_release_paths']==tuple(lineage)
    assert meta['receipt_predecessor']==(MONITOR_BASE_BUILD,INTERMEDIATE_BUILD)


@pytest.mark.parametrize('index',[0,1,2])
def test_monitor_release_requires_every_rollback_edge(lineage,index):
    edit(lineage[index]/'app/VERSION.json',rollback_compatible_builds=['f'*64])
    with pytest.raises(Hold):installed()


@pytest.mark.parametrize('index',[0,1,2,3])
@pytest.mark.parametrize('field',['version','release_id'])
def test_monitor_release_checks_all_identities(lineage,index,field):
    if field=='version':edit(lineage[index]/'app/VERSION.json',build_id='7'*64)
    else:edit(lineage[index]/'RELEASE.json',release_id='other-folder')
    with pytest.raises(Hold):installed()


@pytest.mark.parametrize('fault',['missing','skip','cycle','cycle_after_anchor','symlink','repeated_build'])
def test_monitor_release_refuses_unproven_paths(lineage,fault):
    now,b3,b5,anchor=lineage
    if fault=='missing':(b5/'app/VERSION.json').unlink()
    elif fault=='skip':edit(b3/'RELEASE.json',previous=str(anchor))
    elif fault=='cycle':edit(b3/'RELEASE.json',previous=str(now))
    elif fault=='cycle_after_anchor':edit(anchor/'RELEASE.json',previous=str(b5))
    elif fault=='symlink':
        alias=b5.parent/'other';alias.symlink_to(b5,target_is_directory=True)
        edit(b3/'RELEASE.json',previous=str(alias))
    else:
        edit(now/'RELEASE.json',build_id=INTERMEDIATE_BUILD)
        edit(now/'app/VERSION.json',build_id=INTERMEDIATE_BUILD)
    with pytest.raises(Hold):installed()


def handoff():
    case=Case('v','operator','uid','wb',BASE_BUILD,100,'a'*64,200,'b'*64,'source','c'*64,'d'*64)
    binding={'version':4}
    prefs={'context_version':201,'context_id':'current-context','context_ready':False,
           'relay_key_confirmation_pending':True,'relay_wire_epoch':'e'*32}
    receipt={'operation':OPERATION,'binding_version':4,'context_sha256':sha(prefs['context_id']),
             'challenge_sha256':sha(prefs['relay_wire_epoch']),'source_sha256':case.local_retirement_sha256,
             'desktop_sha256':'1'*64}
    return case,binding,prefs,receipt


@pytest.mark.parametrize('issued_on',[MONITOR_BASE_BUILD,INTERMEDIATE_BUILD])
def test_inherited_receipt_keeps_original_evidence_and_echo_gates(lineage,issued_on):
    current,meta=installed();case,row,prefs,receipt=handoff()
    receipt['target_build']=issued_on
    def status(r):
        return case.receipt_state(row,prefs,r,current,receipt_predecessor=meta['receipt_predecessor'])
    assert status(receipt)=='WAITING_FOR_COLLECTOR'
    for field,value in (('challenge_sha256','a'*64),('source_sha256','b'*64),('desktop_sha256','x'),
                        ('context_sha256','c'*64),('binding_version',5),('target_build',BASE_BUILD),
                        ('operation','someone-else')):
        with pytest.raises(Hold):status({**receipt,field:value})
    prefs.update(context_ready=True,relay_key_confirmation_pending=False)
    assert status(receipt)=='SERVICE_CONFIRMED'


@pytest.mark.parametrize('not_proof',[None,MONITOR_BASE_BUILD,INTERMEDIATE_BUILD,
                                      (INTERMEDIATE_BUILD,MONITOR_BASE_BUILD),(MONITOR_BASE_BUILD,)])
def test_supplying_b3_without_ordered_ancestry_cannot_grant_inheritance(not_proof):
    case,row,prefs,receipt=handoff()
    with pytest.raises(Hold):
        case.receipt_state(row,prefs,{**receipt,'target_build':MONITOR_BASE_BUILD},CURRENT,receipt_predecessor=not_proof)
