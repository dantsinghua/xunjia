"""Real self-contained capsule main to worker/job/public log; no production I/O."""
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from deploy import build_incremental as builder,qa_history_migration as migration
from deploy.remote_upgrade import apply_capsule
from server.qa_history import QAHistory
from server.upgrade_control import UpgradeStore
from server.upgrade_diagnostics import event,log_text,snapshot
from tests.release.test_incremental_capsule import sample,seal,write,load

ROOT=Path(__file__).resolve().parents[2]
CONFLICT='QA_HISTORY_SQLITE_TARGET_CONFLICT'


@pytest.fixture
def diagnostic_capsule(tmp_path):
    old=sample(tmp_path/'old','a'*64,'# synthetic old app\n')
    new=sample(tmp_path/'new','b'*64,'# synthetic new app\n')
    for bundle in (old,new):
        for name in ('__init__.py','schema.py','health.py','db.py','qa_history.py',
                     'negotiation/__init__.py','negotiation/schema.py'):
            write(bundle,'app/server/'+name,(ROOT/'server'/name).read_bytes())
    for name in ('common.py','sysutil.py','mount_xunjia.py', 'mount_bootstrap.py','database_upgrade.py','qa_history_migration.py'):
        write(new,'deploy/'+name,(ROOT/'deploy'/name).read_bytes())
    write(new,'deploy/manager.py',(ROOT/'tests/acceptance/dpr_diagnostic_manager_fixture_20261103.py').read_bytes())
    write(new,'sql/oceanbase/005_qa_history.sql',(ROOT/'sql/oceanbase/005_qa_history.sql').read_bytes())
    seal(old,'a'*64);seal(new,'b'*64)
    prefix=tmp_path/'site';jid='a'*32;stage=prefix/'state/upgrade/jobs'/jid
    script=stage/'upgrade.py';builder.build([old],new,script)
    # Only owned fixture directories participate in discovery. The complete CLI
    # and error handler remain production code, with no launcher/AST replacement.
    script.write_text(script.read_text().replace("DISCOVERY_ROOTS = (Path('/home'), Path('/root'))",'DISCOVERY_ROOTS = ()'))
    capsule=load(script)
    for name in capsule.CAPSULE['installed_files']['a'*64]:
        source=old/('app/'+name)
        if not source.is_file():source=old/name
        write(prefix,'app/'+name,source.read_bytes())
    write(prefix,'config/xunjia.env','SYNTHETIC_CONFIG=preserve\n')
    history=QAHistory(prefix/'state/qa-history.db');sid=history.create('owner')['id']
    tid,_=history.claim('owner',sid,'request-one','SOURCE_PRIVATE_QUESTION')
    history.finish('owner',tid,{'answer':'SOURCE_PRIVATE_ANSWER'})
    target=prefix/'state/target.sqlite'
    with sqlite3.connect(target) as db:
        for name,columns in migration.SCHEMA.items():
            db.execute('CREATE TABLE '+name+' ('+','.join('`'+key+'` '+('REAL' if kind=='double' else 'TEXT')+
                (' PRIMARY KEY' if key==next(iter(columns)) else '') for key,(kind,length) in columns.items())+')')
        with migration.sqlite_source(history.path) as source:
            for name,row in migration.source_rows(source):
                if name=='xj2_qa_turn':row['result']=json.dumps({'answer':'TARGET_PRIVATE_ANSWER'})
                db.execute('INSERT INTO '+name+' ('+','.join('`'+key+'`' for key in row)+') VALUES ('+','.join('?' for _ in row)+')',tuple(row.values()))
    store=UpgradeStore(prefix/'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',(jid,'verifying','owner',1,1))
    return prefix,stage,script,old,store,jid,history.path,target


@pytest.mark.parametrize('kind',['real-conflict','plain-code','plain-secret','fake-code','fake-class','controlled-secret','controlled-connection'])
def test_self_contained_cli_preserves_only_genuine_controlled_migration_code(diagnostic_capsule,kind):
    prefix,stage,script,old,store,jid,source,target=diagnostic_capsule
    (prefix/'state/fault-kind').write_text(kind)
    before={path:hashlib.sha256(path.read_bytes()).hexdigest() for path in (source,target)}
    result=subprocess.run([sys.executable,'-I','-B',str(script),'--bundle',str(old),'--prefix',str(prefix),'--check'],
                          cwd=stage,capture_output=True,text=True,timeout=30)
    assert result.returncode==2,result.stdout+result.stderr
    assert 'Traceback' not in result.stderr and 'ModuleNotFoundError' not in result.stderr
    expected=CONFLICT if kind=='real-conflict' else 'INCREMENTAL_FAILED_VALUEERROR'
    lines=result.stderr.strip().splitlines();assert len(lines)==2,result.stderr
    metadata=json.loads(lines[0])
    assert metadata['code']==lines[1]==expected
    assert metadata['phase']=='preflight' and metadata['error_type'] in ('ValueError','MigrationError')
    if kind=='real-conflict':
        origin=json.loads((prefix/'state/exception-origin.json').read_text())
        assert origin['type']=='MigrationError' and origin['code']==CONFLICT
        assert Path(origin['source_module']).is_relative_to(old.parent/('xunjia-update-'+('b'*16)))
    with pytest.raises(ValueError) as failure:apply_capsule(stage,old,prefix,apply=False)
    assert str(failure.value)==expected
    store.update(jid,'failed',code=expected);event(store,jid,'preflight',expected)
    diagnostic=snapshot(store,jid);public=log_text(store,jid)
    assert diagnostic['job']['code']==expected
    assert any(row['code']==expected for row in diagnostic['events'])
    assert expected in public.rsplit('check.log',1)[-1], 'The per-log structured diagnostic must retain its safe concrete code'
    for secret in ('CONNECTION_PASSWORD_MUST_NOT_LEAK','SECRET_MESSAGE_MUST_NOT_LEAK',
                   'QA_HISTORY_PRIVATE_SECRET_MUST_NOT_LEAK','SOURCE_PRIVATE_QUESTION','SOURCE_PRIVATE_ANSWER','TARGET_PRIVATE_ANSWER'):
        assert secret not in result.stdout+result.stderr+public
    if kind!='real-conflict':assert CONFLICT not in result.stdout+result.stderr+public
    assert before=={path:hashlib.sha256(path.read_bytes()).hexdigest() for path in before}
