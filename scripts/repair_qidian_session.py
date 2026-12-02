"""Operator-supervised Qidian handoff for one reviewed incident. Run with the installed Python.
check and verify only observe. prepare requires the business unit already stopped, leaves it stopped
and stages one database transaction. Restart using the normal service entry; verify checks the real echo.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

PREFIX = Path('/home/xunjia')
REVIEW = Path('/root/xj-handoff-5959')
APP = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from server.qidian_session_repair import (
    BASE_BUILD as HANDOFF_BASE, HANDOFF_BUILDS, INTERMEDIATE_BUILD, MONITOR_BASE_BUILD, Case, Hold, OPERATION, require,
)

def release_json(path):
    require(path.is_file() and path.resolve()==path, 'INVALID_RELEASE_METADATA')
    value=json.loads(path.read_bytes())
    require(isinstance(value,dict), 'INVALID_RELEASE_METADATA')
    return value

def previous_release(meta, seen):
    raw=meta.get('previous')
    require(isinstance(raw,str) and raw, 'UNEXPECTED_PREVIOUS_RELEASE')
    path=Path(raw)
    require(path.is_absolute() and path.parent==PREFIX/'releases' and path.is_dir()
            and path.resolve()==path and path not in seen, 'UNEXPECTED_PREVIOUS_RELEASE')
    previous=release_json(path/'RELEASE.json')
    require(previous.get('release_id',path.name)==path.name, 'UNEXPECTED_PREVIOUS_RELEASE')
    return path,previous

def release_version(path, meta):
    version=release_json(path/'app/VERSION.json')
    require(isinstance(meta.get('build_id'),str) and meta['build_id']
            and version.get('build_id')==meta['build_id'], 'UNSUPPORTED_RELEASE_LINEAGE')
    return version

def permits_rollback(version, build):
    allowed=version.get('rollback_compatible_builds')
    return isinstance(allowed,list) and build in allowed

def release(case):
    app=(PREFIX/'app').resolve(strict=True)
    require(app==APP and app.parent.parent==PREFIX/'releases' and app.name=='app','WRONG_RELEASE_LOCATION')
    current=app.parent
    if os.path.lexists(PREFIX/'current'):
        require((PREFIX/'current').resolve(strict=True)==current, 'WRONG_RELEASE_LOCATION')
    meta=release_json(current/'RELEASE.json')
    require(meta.get('release_id',current.name)==current.name, 'WRONG_RELEASE_LOCATION')
    version=release_version(current,meta)
    paths = [current]
    previous,parent_meta=previous_release(meta,paths)
    parent=parent_meta.get('build_id')
    allowed=(case.prior_build, *HANDOFF_BUILDS[1:])
    require(any(permits_rollback(version,b) for b in allowed), 'UNSUPPORTED_RELEASE_LINEAGE')
    require(parent in allowed and parent!=version['build_id'], 'UNEXPECTED_PREVIOUS_RELEASE')
    if parent == MONITOR_BASE_BUILD:
        require(case.prior_build == HANDOFF_BASE and re.fullmatch('[0-9a-f]{64}',version['build_id']),
                'UNSUPPORTED_RELEASE_LINEAGE')
    if parent==case.prior_build:
        expected=(parent,)
    else:
        require(case.prior_build==HANDOFF_BASE, 'UNSUPPORTED_RELEASE_LINEAGE')
        expected=tuple(reversed(HANDOFF_BUILDS[:HANDOFF_BUILDS.index(parent)+1]))
    require(version['build_id'] not in expected, 'UNSUPPORTED_RELEASE_LINEAGE')
    if version['build_id'] in HANDOFF_BUILDS[1:]:
        require(parent==HANDOFF_BUILDS[HANDOFF_BUILDS.index(version['build_id'])-1], 'UNEXPECTED_PREVIOUS_RELEASE')

    child_version=version
    for index,build in enumerate(expected):
        if index:
            previous,parent_meta=previous_release(parent_meta,paths)
        require(parent_meta.get('build_id')==build, 'UNEXPECTED_PREVIOUS_RELEASE')
        require(permits_rollback(child_version,build), 'UNSUPPORTED_RELEASE_LINEAGE')
        paths.append(previous)
        # The original direct contract may predate a retained anchor VERSION.json.
        # Every role in a multi-release chain must prove its own installed version.
        if len(expected)>1 or os.path.lexists(previous/'app/VERSION.json'):
            child_version=release_version(previous,parent_meta)
        if len(expected)==len(HANDOFF_BUILDS):
            require(parent_meta.get('release_id')==previous.name, 'UNEXPECTED_PREVIOUS_RELEASE')
    if len(expected)==len(HANDOFF_BUILDS):
        require(meta.get('release_id')==current.name, 'WRONG_RELEASE_LOCATION')
    anchor_previous=parent_meta.get('previous')
    if anchor_previous:
        require(isinstance(anchor_previous,str), 'UNEXPECTED_PREVIOUS_RELEASE')
        before=Path(anchor_previous)
        require(before.parent==PREFIX/'releases' and before.resolve()==before and before not in paths,
                'UNEXPECTED_PREVIOUS_RELEASE')

    paths=tuple(paths)
    receipt_predecessor = None
    if len(expected) > 1:
        receipt_predecessor = INTERMEDIATE_BUILD if len(expected) == 2 else expected[:-1]
    # Both fields describe this physical read; RELEASE.json cannot supply receipt authority.
    return version['build_id'],{**meta,'handoff_release_paths':paths,'receipt_predecessor':receipt_predecessor}

@contextmanager
def control_barrier():
    # Use the same lock order and file as the deployed worker, without initializing or rewriting its ledger.
    from sysutil import exclusive_lock
    from server.upgrade_barrier import deployment_blockers
    root=PREFIX/'state/upgrade'
    require(root.resolve()==root and (root/'upgrades.db').is_file(),'UPGRADE_CONTROL_UNVERIFIED')
    def check_lock(fd):
        mode=os.fstat(fd)
        require(stat.S_ISREG(mode.st_mode) and mode.st_nlink==1 and mode.st_uid==0 and not mode.st_mode & 0o077,
                'UPGRADE_CONTROL_LOCK_UNSAFE')
    with exclusive_lock(root/'operation.lock',lambda:Hold('UPGRADE_CONTROL_BUSY'),verify=check_lock):
        require(not deployment_blockers(PREFIX),'DEPLOYMENT_CHANGED_OR_OPEN')
        yield

def run(action):
    # The same OS trust boundary as the installed upgrade command. No web endpoint.
    require(os.geteuid()==0,'OS_MAINTAINER_REQUIRED')
    case=Case.load(REVIEW)
    build,meta=release(case)
    sys.path.insert(0,str(APP/'deploy'))
    from common import effective_env, read_env, verify_payload
    from manager import Manager, SystemService
    from server.db import Database
    env=effective_env(read_env(PREFIX/'config/xunjia.env'),PREFIX,APP)
    url=env['XUNJIA_DATABASE_URL']
    require(urlsplit(url).path=='/xunjia_business','WRONG_BUSINESS_DATABASE')
    state=Path(env['XUNJIA_STATE_DIR'])
    require(state.is_absolute() and state.resolve()==state,'INVALID_BUSINESS_STATE_DIRECTORY')
    db=Database(url)
    try:
        require(db.mysql,'OCEANBASE_MYSQL_REQUIRED')
        service=SystemService('xunjia-agent.service',PREFIX)
        manager=Manager(APP,PREFIX,service=service)
        def inspect(tx):
            result=case.observe(tx,build,receipt_predecessor=meta.get('receipt_predecessor'))
            if result['status']=='SERVICE_CONFIRMED':
                _,p,_,_=case.read(tx)
                if not case.has_accepted_echo(state,p):result['status']='MATCHING_ECHO_NOT_OBSERVED'
            return result
        with db.transaction(write=False,snapshot=True) as tx:
            result=inspect(tx)
            if action!='prepare' or result['status']!='NOT_PREPARED':
                require(release(case)==(build,meta),'DEPLOYMENT_CHANGED_OR_OPEN')
                return result
            _,p,sending,_=case.read(tx)
            case.preconditions(p,sending,result['unsettled'])
        evidence=case.evidence(REVIEW,time.time())
        with control_barrier(),manager.lock():
            require(release(case)==(build,meta) and not manager.unfinished(),'DEPLOYMENT_CHANGED_OR_OPEN')
            verify_payload(APP, meta['payload'])
            service.validate(required=True)
            def barriers(_,preferences):
                service.assert_quiescent()
                case.check_journals(state,preferences)
                fresh=case.evidence(REVIEW,time.time())
                require(fresh==evidence,'FIELD_EVIDENCE_CHANGED')
                return fresh
            service.assert_quiescent()
            with db.transaction() as tx:
                status=case.prepare(tx,build,barriers,receipt_predecessor=meta.get('receipt_predecessor'))
                service.assert_quiescent()
            if status=='SERVICE_CONFIRMED':
                with db.transaction(write=False,snapshot=True) as tx:return inspect(tx)
            return {'status':status,'operation':OPERATION}
    finally:
        db.close()

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('check','prepare','verify'))
    args=parser.parse_args(argv)
    try:
        result=run(args.action)
    except Exception as exc:
        # Database errors may include customer connection details. Only expose their type.
        result={'status':'HOLD','code':str(exc) if isinstance(exc,Hold) else type(exc).__name__}
    print(json.dumps(result,ensure_ascii=False))
    return 2 if result['status']=='HOLD' else 0

if __name__=='__main__':
    raise SystemExit(main())
