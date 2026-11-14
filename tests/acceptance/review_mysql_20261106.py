"""Explicit owned-MySQL index gates. Collecting this file never starts Docker.

Run only with the leader's resource admission; this is not OceanBase acceptance.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import time

import pytest

from tests.acceptance.remediation_mysql_20261102 import isolated_mysql
from tests.acceptance.dpr_mysql_20261102 import prepare_db
from server.db import Database, Transaction
from server.negotiation.schema import migrate_physical_thread_index


@pytest.fixture
def mysql_site(isolated_mysql):
    class Endpoint(tuple):
        def __repr__(self):
            return '<owned isolated MySQL endpoint; credentials omitted>'
    connection, url = isolated_mysql
    prepare_db(connection)
    with connection.cursor() as cursor:
        cursor.executemany('INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,'
            'ingest_revision,analyzed_revision) VALUES(%s,%s,%s,%s,%s,0,0)',
            [(f'thread-{i:04}', f'owner-{i:04}', 'synthetic-wb', f'account-{i:04}', f'peer-{i:04}')
             for i in range(256)])
    return Endpoint((connection, url))


def test_real_mysql_physical_lookup_uses_full_nonunique_index(mysql_site):
    connection, _ = mysql_site
    with connection.cursor() as cursor:
        cursor.execute('EXPLAIN SELECT thread_id FROM xj2_thread WHERE account_uid=%s AND peer_uid=%s',
                       ('account-0123', 'peer-0123'))
        plan = cursor.fetchone()
        assert plan['key'] == 'idx_xj2_thread_physical', plan
        assert plan['type'] in ('ref', 'const'), plan
        cursor.execute("SELECT COLUMN_NAME,NON_UNIQUE,SEQ_IN_INDEX,SUB_PART FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA='xunjia_business' AND TABLE_NAME='xj2_thread' "
            "AND INDEX_NAME='idx_xj2_thread_physical' ORDER BY SEQ_IN_INDEX")
        rows = cursor.fetchall()
    assert [(row['COLUMN_NAME'], row['NON_UNIQUE'], row['SEQ_IN_INDEX'], row['SUB_PART']) for row in rows] == [
        ('account_uid', 1, 1, None), ('peer_uid', 1, 2, None)]


@pytest.mark.parametrize('same_physical_peer', [False, True])
def test_real_mysql_two_connection_lock_scope(mysql_site, same_physical_peer):
    connection, url = mysql_site
    with connection.cursor() as cursor:
        cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
    connection.begin()
    with connection.cursor() as cursor:
        cursor.execute('SELECT thread_id FROM xj2_thread WHERE account_uid=%s AND peer_uid=%s FOR UPDATE',
                       ('account-0123', 'peer-0123'))
        assert cursor.fetchone()['thread_id'] == 'thread-0123'
    entered = Event()
    def second_connection():
        index = 123 if same_physical_peer else 124
        with Database(url).transaction() as tx:
            tx.execute('SET innodb_lock_wait_timeout=10')
            entered.set()
            row = tx.execute('SELECT thread_id FROM xj2_thread WHERE account_uid=? AND peer_uid=? FOR UPDATE',
                             (f'account-{index:04}', f'peer-{index:04}')).fetchone()
            return row['thread_id']
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(second_connection)
        try:
            assert entered.wait(3)
            if not same_physical_peer:
                assert pending.result(timeout=3) == 'thread-0124', 'Unrelated physical accounts must not wait on this row'
            else:
                deadline = time.monotonic() + 5
                blocked = False
                while time.monotonic() < deadline:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT COUNT(*) n FROM performance_schema.data_lock_waits w "
                            "JOIN performance_schema.data_locks l ON l.ENGINE_LOCK_ID=w.REQUESTING_ENGINE_LOCK_ID "
                            "AND l.ENGINE=w.ENGINE WHERE l.OBJECT_SCHEMA='xunjia_business' AND l.OBJECT_NAME='xj2_thread'")
                        blocked = cursor.fetchone()['n'] > 0
                    if blocked:
                        break
                    if pending.done():
                        pytest.fail('Same physical row was not serialized')
                    time.sleep(.05)  # Observe a real server lock wait, not a guessed timing barrier.
                assert blocked and not pending.done()
        finally:
            connection.rollback()
        assert pending.result(timeout=5) == ('thread-0123' if same_physical_peer else 'thread-0124')


def test_real_mysql_explicit_index_migration_is_readonly_then_idempotent_and_preserves_rows(mysql_site):
    connection, _ = mysql_site
    with connection.cursor() as cursor:
        cursor.execute('SELECT * FROM xj2_thread ORDER BY thread_id')
        before = cursor.fetchall()
        cursor.execute('DROP INDEX idx_xj2_thread_physical ON xj2_thread')
    tx = Transaction(connection, True)
    assert migrate_physical_thread_index(tx) == {'ready': False, 'changed': False}
    with connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) n FROM information_schema.STATISTICS WHERE TABLE_SCHEMA='xunjia_business' "
                       "AND TABLE_NAME='xj2_thread' AND INDEX_NAME='idx_xj2_thread_physical'")
        assert cursor.fetchone()['n'] == 0
    assert migrate_physical_thread_index(tx, apply=True) == {'ready': True, 'changed': True}
    assert migrate_physical_thread_index(tx, apply=True) == {'ready': True, 'changed': False}
    with connection.cursor() as cursor:
        cursor.execute('SELECT * FROM xj2_thread ORDER BY thread_id')
        assert cursor.fetchall() == before


def test_real_mysql_unknown_still_blocks_same_physical_peer(mysql_site, tmp_path, monkeypatch):
    # Retain the established observable claim/execution contract on this new
    # physical index, including an old RR snapshot and a later native receipt.
    from tests.acceptance.dpr_mysql_20261102 import test_dpr04_mysql_claim_sees_late_other_owner_unknown_after_snapshot
    connection, url = mysql_site
    # The established scenario initializes its own fresh schema; use the
    # already-owned database but prevent duplicate schema recreation.
    import tests.acceptance.dpr_mysql_20261102 as legacy
    monkeypatch.setattr(legacy, 'prepare_db', lambda _: None)
    test_dpr04_mysql_claim_sees_late_other_owner_unknown_after_snapshot((connection, url), tmp_path, monkeypatch)
