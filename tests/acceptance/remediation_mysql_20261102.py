"""Explicit isolated MySQL8 fresh-install gate; never uses customer DB settings.
Run explicitly: .venv/bin/python -m pytest -q -s tests/acceptance/remediation_mysql_20261102.py
"""
import json
from pathlib import Path
import secrets
import subprocess
import time

import pymysql
import pytest


@pytest.fixture
def isolated_mysql(tmp_path,allow_owned_loopback_endpoint):
    secret=secrets.token_hex(24)
    env=tmp_path/'mysql.env';env.write_text('MYSQL_ROOT_PASSWORD='+secret+'\n');env.chmod(0o600)
    name='xj-remediation-qa-'+secrets.token_hex(6)
    cid=subprocess.check_output(['docker','run','-d','--name',name,'--label','audit=xunjia-remediation-20261102',
        '--env-file',str(env),'-p','127.0.0.1::3306','mysql:8.0'],text=True,timeout=60).strip()
    (tmp_path/'resource.json').write_text(json.dumps({'container_id':cid,'name':name}))
    connection=None
    try:
        port=int(subprocess.check_output(['docker','port',cid,'3306/tcp'],text=True,timeout=15).strip().rsplit(':',1)[1])
        allow_owned_loopback_endpoint('127.0.0.1',port)
        deadline=time.monotonic()+120
        while True:
            try:
                connection=pymysql.connect(host='127.0.0.1',port=port,user='root',password=secret,autocommit=True,
                                           cursorclass=pymysql.cursors.DictCursor,connect_timeout=2)
                break
            except pymysql.Error:
                if time.monotonic()>deadline:raise AssertionError('OWNED_MYSQL_START_TIMEOUT') from None
                time.sleep(1)
        yield connection,f'mysql://root:{secret}@127.0.0.1:{port}/xunjia_business'
    finally:
        if connection is not None:connection.close()
        subprocess.run(['docker','stop','--timeout','10',cid],check=True,capture_output=True,timeout=30)
        subprocess.run(['docker','rm','--volumes',cid],check=True,capture_output=True,timeout=15)
        env.unlink()


def test_fresh_plan_boots_real_mysql_api_with_all_qa_tables_and_registration(isolated_mysql,tmp_path,monkeypatch):
    from deploy.database_upgrade import plan_fresh,verify_fresh
    from server.app import create_app
    from server.auth import AuthConfig
    from server.quote_control import QuoteControl
    from server.qa_history import OceanBaseHistory
    connection,url=isolated_mysql
    plan=plan_fresh({'database_exists':False,'objects':[],'external_references':[],'routines':[],'events':[]})
    with connection.cursor() as q:
        for step in plan['steps']:q.execute(step['sql'])
    assert verify_fresh(connection)['ready'] is True
    monkeypatch.setenv('XUNJIA_PREFIX',str(tmp_path/'site'))
    app=create_app(database_url=url,enable_background=False,
        quote_control=QuoteControl(directory=tmp_path/'quotes'),
        auth_config=AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-session-secret-at-least-32', state_dir=str(tmp_path / "state")))
    history=OceanBaseHistory(app.state.inquiry.store.db)
    assert history.database.mysql
    with connection.cursor() as q:
        q.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA='xunjia_business'")
        names={row['TABLE_NAME'] for row in q.fetchall()}
        assert {'xj2_qa_session','xj2_qa_turn','xj2_qa_meta','xj2_qa_import'}<=names
        q.execute("SELECT value FROM xunjia_business.xj2_qa_meta WHERE `key`='created_at'")
        assert q.fetchone()['value']>0
    sid=history.create('synthetic-owner')['id'];tid,_=history.claim('synthetic-owner',sid,'request-001','isolated question')
    history.finish('synthetic-owner',tid,{'answer':'isolated answer'})
    assert history.read('synthetic-owner',sid)['messages'][-1]['text']=='isolated answer'
    with pytest.raises(LookupError):history.read('other-owner',sid)


def test_runtime_without_ddl_privileges_rejects_missing_qa_schema_without_repair(isolated_mysql,tmp_path,monkeypatch):
    from deploy.database_upgrade import plan_fresh
    from server.app import create_app
    from server.auth import AuthConfig
    from server.quote_control import QuoteControl
    connection,url=isolated_mysql
    plan=plan_fresh({'database_exists':False,'objects':[],'external_references':[],'routines':[],'events':[]})
    secret=secrets.token_hex(24)
    with connection.cursor() as q:
        for step in plan['steps']:q.execute(step['sql'])
        q.execute("CREATE USER 'synthetic_runtime'@'%%' IDENTIFIED BY %s",(secret,))
        q.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON xunjia_business.* TO 'synthetic_runtime'@'%'")
        q.execute('DROP TABLE xunjia_business.xj2_qa_import')
    monkeypatch.setenv('XUNJIA_PREFIX',str(tmp_path/'site'))
    restricted='mysql://synthetic_runtime:'+secret+'@'+url.split('@',1)[1]
    with pytest.raises(ValueError,match='QA_HISTORY_SCHEMA_MIGRATION_REQUIRED'):
        create_app(database_url=restricted,enable_background=False,
            quote_control=QuoteControl(directory=tmp_path/'quotes'),
            auth_config=AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-session-secret-at-least-32', state_dir=str(tmp_path / "state")))
    with connection.cursor() as q:
        q.execute("SELECT COUNT(*) n FROM information_schema.TABLES WHERE TABLE_SCHEMA='xunjia_business' AND TABLE_NAME='xj2_qa_import'")
        assert q.fetchone()['n']==0
    assert not list((tmp_path/'site').rglob('qa-history.db'))


@pytest.mark.parametrize('outcome',['commit','rollback'])
def test_configuration_recovery_waits_for_real_mysql_transaction_fence(isolated_mysql,tmp_path,outcome):
    from concurrent.futures import ThreadPoolExecutor
    from server.negotiation.application_store import ApplicationStore
    from server.institution_transition import ConfigTransition
    from server.institution_settings import atomic_write
    from server.schema import statements
    from server.db import Database
    connection,url=isolated_mysql
    with connection.cursor() as q:q.execute('CREATE DATABASE xunjia_business CHARACTER SET utf8mb4')
    Database(url).initialize(statements(mysql=True))
    store=ApplicationStore(url);store.bind_account('owner','account','wb')
    config=tmp_path/'institution.json';before=b'old revision';after=b'new revision'
    atomic_write(config,before);transition=ConfigTransition(config,store)
    intent=transition.prepare('owner',before,after)
    transaction=store.db.transaction();tx=transaction.__enter__();closed=False
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            transition.begin(tx,intent)
            tx.execute('DELETE FROM xj2_binding WHERE owner_id=?',('owner',))
            transition.mark_committed(tx,intent)
            atomic_write(config,after)
            def recover():
                with transition.locked():return transition.recover()
            pending=pool.submit(recover)
            deadline=time.monotonic()+10;blocked=False
            while time.monotonic()<deadline:
                with connection.cursor() as q:
                    q.execute("SELECT COUNT(*) n FROM performance_schema.data_lock_waits w JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID=w.REQUESTING_ENGINE_LOCK_ID AND l.ENGINE=w.ENGINE WHERE l.OBJECT_SCHEMA='xunjia_business' AND l.OBJECT_NAME='xj2_audit'")
                    blocked=q.fetchone()['n']>0
                if blocked:break
                if pending.done():pytest.fail('Recovery completed before the database commit outcome was known')
                time.sleep(.05)  # Observe an actual server-side row-lock wait, not a guessed sleep barrier.
            assert blocked and not pending.done()
            assert config.read_bytes()==after and transition.journal.exists()
            getattr(tx.connection,outcome)()
            transaction.__exit__(None,None,None);closed=True
            assert pending.result(timeout=10)==('committed' if outcome=='commit' else 'restored')
        finally:
            if not closed:
                tx.connection.rollback();transaction.__exit__(None,None,None)
    assert config.read_bytes()==(after if outcome=='commit' else before)
    assert (store.binding_for('owner') is None)==(outcome=='commit')
    assert not transition.journal.exists()
