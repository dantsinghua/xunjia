"""Explicit DPR05 migration and DPR04 concurrency gate on owned MySQL 8."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, RLock
from types import SimpleNamespace
import hashlib
import time

import pytest

from tests.acceptance.remediation_mysql_20261102 import isolated_mysql
from tests.acceptance.test_dpr_history_20261102 import completed
from tests.acceptance.test_remediation_backend_20261102 import Clock, submit, receipt
from deploy import qa_history_migration as migration
from server.qa_history import QAHistory, OceanBaseHistory
from server.negotiation.application_store import ApplicationStore
from server.negotiation.service import Inquiry
from server.institution_selection import InstitutionSelection


@pytest.fixture
def mysql_site(isolated_mysql):
    class ConnectionScope(tuple):
        def __repr__(self): return '<owned isolated MySQL endpoint; credentials omitted>'
    return ConnectionScope(isolated_mysql)


def prepare_db(connection):
    from deploy.database_upgrade import plan_fresh
    plan = plan_fresh({'database_exists': False, 'objects': [], 'external_references': [],
                       'routines': [], 'events': []})
    with connection.cursor() as query:
        for step in plan['steps']: query.execute(step['sql'])
        query.execute('USE xunjia_business')


def test_dpr05_real_mysql_roundtrip_preserves_both_ends_and_rejects_same_fact(mysql_site, tmp_path):
    connection, url = mysql_site
    prepare_db(connection)
    source = QAHistory(tmp_path / 'source.db')
    store = ApplicationStore(url)
    target = OceanBaseHistory(store.db)
    owner = 'owner'
    sid = source.create(owner)['id']
    original = completed(source, owner, sid, 'request-one', 'first')
    def transfer(apply=True):
        connection.begin()
        try:
            with migration.sqlite_source(source.path) as source_db:
                result = migration.transfer(connection, source_db, set(migration.SCHEMA), 'e' * 64, apply=apply)
            connection.commit()
            return result
        except BaseException:
            connection.rollback()
            raise
    transfer()
    completed(target, owner, sid, 'target-only-request', 'target-only')
    completed(source, owner, sid, 'source-after-rollback', 'after rollback')
    transfer(False)
    transfer()
    transfer()
    answers = [m['text'] for m in target.read(owner, sid)['messages'] if m['role'] == 'ai']
    assert sorted(answers) == ['after rollback', 'first', 'target-only']
    with connection.cursor() as query:
        query.execute('SELECT MAX(CHAR_LENGTH(source)) AS n FROM xj2_qa_import')
        assert query.fetchone()['n'] <= 160
    target.finish(owner, original, {'answer': 'target-edited'})
    source.finish(owner, original, {'answer': 'source-edited'})
    before = target.read(owner, sid)
    with pytest.raises(migration.MigrationError, match='CONFLICT'):
        transfer()
    assert target.read(owner, sid) == before
    assert source.read(owner, sid)['messages'][1]['text'] == 'source-edited'


def test_dpr04_mysql_claim_sees_late_other_owner_unknown_after_snapshot(mysql_site, tmp_path, monkeypatch):
    connection, url = mysql_site
    prepare_db(connection)
    clock = Clock()
    store = ApplicationStore(url, clock=clock)
    store.bind_account('owner', 'account', 'workbench')
    service = Inquiry(store)
    old = submit(service)[0]['command_id']
    assert service.commands_core.claim('owner', old)
    receipt(service, old, 'FAILED', 'initial-terminal-failed')
    class Runtime:
        configured = True
        _lock = RLock()
        from server.institution_runtime import InstitutionRuntime
        _credential_tags = staticmethod(InstitutionRuntime._credential_tags)
        config = {'base_url': 'https://workspace-fixture.invalid'}
        keys = SimpleNamespace(institution_id='isolated-institution', sign_key=b'test-only-wire-key'.ljust(32, b'0'))
        directory = SimpleNamespace(
            account=lambda wb, uid: {'channel': 'qidian', 'account_id': 'slot-' + uid,
                                    'capabilities': ['negotiation-v22-watermark']},
            contacts=lambda wb, uid, owner: {'updated_at': clock(), 'contacts': []})
        def availability(self, wb, uid): return {'ready': True}
        def online(self, wb, uid): return True
        def current_adapter(self, owner): return None
        def adapter(self, owner, wb, uid, preferences):
            return SimpleNamespace(context_ready=True, binding=SimpleNamespace(
                owner_user_id=owner, account_uid=uid, workbench_id=wb))
        def request_context(self, adapter): pass
    selection = InstitutionSelection(store, SimpleNamespace(adapters={}), Runtime())
    selection.select('owner', {'workbench_id': 'workbench', 'account_uid': 'account2', 'expected_version': 1})
    selection.select('new-owner', {'workbench_id': 'workbench', 'account_uid': 'account', 'expected_version': 0})
    store.save_preferences('new-owner', {'context_ready': True})
    new = service.send_direct('new-owner', 'new-request', [dict(code='SYN-A', name='Synthetic',
        our_side='BUY', volume_wan='1000', opening_yield_pct='3.2', limit_yield_pct='3.1',
        step_bp='1', peer_ids=['peer'])])['commands'][0]['command_id']
    # Keep a real RR old snapshot without holding B's authorization row lock.
    # Waiting for A to commit while holding B's lock would impose an artificial
    # test deadlock now that A must atomically revoke B's authorization.
    from server.db import Transaction
    with connection.cursor() as query:query.execute('SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ')
    connection.begin()
    try:
        tx=Transaction(connection,True)
        assert tx.execute('SELECT state FROM xj2_command WHERE command_id=?',(old,)).fetchone()['state']=='FAILED'
        new_row=service.commands_core.get('new-owner',new)
        thread=store._thread(tx,'new-owner',new_row['thread_id'])
        receipt(service,old,'SENT','late-native-sent','native-old',occurred_at=clock())
        assert service.commands_core.get('owner',old)['state']=='UNKNOWN'
        assert tx.execute('SELECT state FROM xj2_command WHERE command_id=?',(old,)).fetchone()['state']=='FAILED'
        assert service.commands_core._physical_busy(tx,thread,new) is True
    finally:connection.rollback()
    assert service.commands_core.claim('new-owner',new) is None
    assert not service.commands_core.execution_permission('new-owner', new)
    assert all(row['command_id'] != old for row in service.commands_core.unresolved('new-owner'))


def test_dpr05_real_run_uses_verified_old_backup_to_continue_legacy_markers(mysql_site, tmp_path, monkeypatch):
    connection, url = mysql_site
    prepare_db(connection)
    prefix = tmp_path / 'installed'
    config = prefix / 'config/xunjia.env'
    config.parent.mkdir(parents=True)
    config.write_text('XUNJIA_DATABASE_URL=' + url.replace('mysql://', 'oceanbase://', 1) + '\n')
    config.chmod(0o600)
    # MySQL executes real schema inspection, DML, transactions and backup work.
    # Only OceanBase product/version admission is a seam; this is not OB acceptance.
    def version_admission(db):
        assert migration.query(db, 'SELECT VERSION() AS version', one=True)['version'].startswith('8.')
    monkeypatch.setattr(migration, 'verify_server', version_admission)
    source = QAHistory(prefix / 'state/qa-history.db')
    sid = source.create('owner')['id']
    completed(source, 'owner', sid, 'original-request', 'original')
    assert migration.run(prefix, apply=True)['status'] == 'MIGRATION_VERIFIED'
    backups = {path: hashlib.sha256(path.read_bytes()).hexdigest()
               for path in (prefix / 'deployments/qa-history-migration').glob('source-*.sqlite3')}
    assert len(backups) == 1
    with connection.cursor() as query:
        query.execute("DELETE FROM xj2_qa_import WHERE source LIKE 'sqlite2:%%'")
    target = OceanBaseHistory(ApplicationStore(url).db)
    completed(target, 'owner', sid, 'new-side-request', 'target-only')
    completed(source, 'owner', sid, 'old-side-request', 'source-only')
    assert migration.run(prefix, apply=False)['status'] == 'MIGRATION_REQUIRED'
    assert migration.run(prefix, apply=True)['status'] == 'MIGRATION_VERIFIED'
    assert migration.run(prefix, apply=True)['status'] == 'ALREADY_APPLIED'
    answers = [m['text'] for m in target.read('owner', sid)['messages'] if m['role'] == 'ai']
    assert sorted(answers) == ['original', 'source-only', 'target-only']
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in backups.items())


def test_dpr05_real_mysql_transfer_failure_rolls_back_rows_and_import_markers(mysql_site, tmp_path, monkeypatch):
    connection, url = mysql_site
    prepare_db(connection)
    source = QAHistory(tmp_path / 'source.db')
    sid = source.create('owner')['id']
    completed(source, 'owner', sid, 'request-one', 'original')
    original_write = migration.write_many
    def fail_turn(db, sql, rows):
        if sql.startswith('INSERT INTO `xunjia_business`.`xj2_qa_turn`'):
            raise RuntimeError('synthetic interrupted DML')
        return original_write(db, sql, rows)
    monkeypatch.setattr(migration, 'write_many', fail_turn)
    connection.begin()
    try:
        with pytest.raises(RuntimeError, match='interrupted DML'):
            with migration.sqlite_source(source.path) as db:
                migration.transfer(connection, db, set(migration.SCHEMA), 'e' * 64, apply=True)
    finally:
        connection.rollback()
    with connection.cursor() as query:
        for table in ('xj2_qa_session', 'xj2_qa_turn', 'xj2_qa_import'):
            query.execute('SELECT COUNT(*) AS n FROM ' + table)
            assert query.fetchone()['n'] == 0
    assert source.read('owner', sid)['messages'][-1]['text'] == 'original'


@pytest.mark.parametrize('new_operation',['claim','permission'])
def test_dpr04_mysql_concurrent_late_receipt_revokes_new_owner_without_deadlock(mysql_site, new_operation, monkeypatch):
    from tests.acceptance.test_dpr_cross_owner_pause_20261103 import handoff,current_scope
    connection,url=mysql_site
    prepare_db(connection)
    clock=Clock();store=ApplicationStore(url,clock=clock)
    store.bind_account('owner','account','workbench')
    service=Inquiry(store);commands=service.commands_core
    old,new=handoff(store,service,clock)
    if new_operation=='permission':assert commands.claim('new-owner',new)
    owner_held,release_owner,late_started=Event(),Event(),Event()
    original_write=store.write
    @contextmanager
    def pause_after_owner_lock(owner):
        with original_write(owner) as tx:
            if owner=='new-owner' and not owner_held.is_set():
                owner_held.set()
                assert release_owner.wait(10),'Test did not release its held authorization lock'
            yield tx
    monkeypatch.setattr(store,'write',pause_after_owner_lock)
    def late():
        late_started.set()
        return receipt(service,old,'FAILED','late-private-conflict-concurrent')
    def current():
        if new_operation=='claim':return commands.claim('new-owner',new)
        return commands.execution_permission('new-owner',new)
    with ThreadPoolExecutor(max_workers=2) as pool:
        right=pool.submit(current)
        assert owner_held.wait(5)
        left=pool.submit(late)
        try:
            assert late_started.wait(5)
            # Observe a real InnoDB lock wait, not a blind scheduling sleep.
            deadline=time.monotonic()+5
            while True:
                with connection.cursor() as query:
                    query.execute('SELECT COUNT(*) AS n FROM performance_schema.data_lock_waits')
                    waiting=query.fetchone()['n']
                if waiting or left.done():break
                if time.monotonic()>deadline:
                    with connection.cursor() as query:
                        query.execute("SELECT PROCESSLIST_STATE,PROCESSLIST_INFO FROM performance_schema.threads WHERE PROCESSLIST_DB='xunjia_business'")
                        detail=query.fetchall()
                    raise AssertionError('No affected-owner row lock wait observed: '+repr(detail))
                time.sleep(.01)
            assert not left.done() and not right.done(), 'Late receipt must serialize with B holding its authorization row'
        finally:release_owner.set()
        assert left.result(timeout=15)=='UNKNOWN'
        right.result(timeout=15)
    monkeypatch.setattr(store,'write',original_write)
    row,member=current_scope(store,commands,new)
    assert member['send_allowed']==0
    assert row['cancel_requested'] or row['state']=='CANCELLED'
    assert not commands.execution_permission('new-owner',new)
    review=commands.review('owner',old)
    commands.adjudicate('owner',old,confirmed=True,expected_result_hash=review['expected_result_hash'],
        status='SENT',native_id='native-A',evidence='Resolve only old owner delivery')
    assert not commands.execution_permission('new-owner',new)
    assert current_scope(store,commands,new)[1]['send_allowed']==0
    assert all(item['command_id']!=old for item in commands.unresolved('new-owner'))


def test_dpr04_mysql_third_owner_change_rolls_back_and_retries_the_owner_set(mysql_site,monkeypatch):
    from tests.acceptance.test_dpr_cross_owner_pause_20261103 import third_owner_handover_race
    connection,url=mysql_site;prepare_db(connection)
    clock=Clock();store=ApplicationStore(url,clock=clock)
    store.bind_account('owner','account','workbench')
    third_owner_handover_race(store,Inquiry(store),clock,monkeypatch)
