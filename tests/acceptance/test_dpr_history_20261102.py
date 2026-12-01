"""DPR05/11: rollback continuation and durable facts outliving capability TTL."""
import json
import sqlite3
from contextlib import contextmanager

import pytest

from deploy import qa_history_migration as migration
from server.qa_history import QAHistory
from server.qa_workflow import QAWorkflow


@pytest.fixture
def migration_pair(tmp_path, monkeypatch):
    """Exercise production merge with a SQL adapter; real MySQL runs separately."""
    history = QAHistory(tmp_path / 'source.db')
    target = sqlite3.connect(tmp_path / 'target.db')
    target.row_factory = sqlite3.Row
    for name, columns in migration.SCHEMA.items():
        target.execute('CREATE TABLE ' + name + ' (' + ','.join('`' + key + '` ' +
            ('REAL' if kind == 'double' else 'TEXT') +
            (' PRIMARY KEY' if key == next(iter(columns)) else '')
            for key, (kind, length) in columns.items()) + ')')
    def sql(statement):
        return statement.replace('`xunjia_business`.', '').replace('%s', '?').replace(' FOR UPDATE', '')
    def query(connection, statement, args=(), one=False):
        cursor = target.execute(sql(statement), args)
        if one:
            row = cursor.fetchone()
            return dict(row) if row else None
        return [dict(row) for row in cursor.fetchall()]
    monkeypatch.setattr(migration, 'query', query)
    monkeypatch.setattr(migration, 'write', lambda connection, statement, args=(): target.execute(sql(statement), args))
    monkeypatch.setattr(migration, 'write_many', lambda connection, statement, rows: target.executemany(sql(statement), rows))
    def transfer(apply=True):
        with target:
            with migration.sqlite_source(history.path) as source:
                return migration.transfer(target, source, set(migration.SCHEMA), 'synthetic-source', apply=apply)
    yield history, target, transfer
    target.close()


def completed(history, owner, sid, request, answer):
    tid, _ = history.claim(owner, sid, request, 'question ' + request)
    history.finish(owner, tid, {'answer': answer})
    return tid


def test_dpr05_rollback_continuation_merges_both_ends_without_losing_turns(migration_pair):
    history, target, transfer = migration_pair
    sid = history.create('owner')['id']
    completed(history, 'owner', sid, 'request-one', 'first')
    transfer()
    with target:
        target.execute('INSERT INTO xj2_qa_turn VALUES(?,?,?,?,?,?,?,?,?)',
            ('target-turn', 'owner', sid, 'target-request', 'target question', 'complete',
             json.dumps({'answer': 'target-only'}), 2, 2))
    completed(history, 'owner', sid, 'request-two', 'after rollback')
    transfer(apply=False)
    transfer()
    transfer()
    rows = target.execute('SELECT result FROM xj2_qa_turn WHERE session_id=?', (sid,)).fetchall()
    assert sorted(json.loads(row[0])['answer'] for row in rows) == ['after rollback', 'first', 'target-only']
    assert len(history.read('owner', sid)['messages']) == 4
    assert target.execute('SELECT updated_at FROM xj2_qa_session WHERE id=?', (sid,)).fetchone()[0] == history.read('owner', sid)['session']['updated_at']


def test_dpr05_same_fact_changed_on_both_sides_is_explicit_conflict(migration_pair):
    history, target, transfer = migration_pair
    sid = history.create('owner')['id']
    tid = completed(history, 'owner', sid, 'request-one', 'first')
    transfer()
    with target:
        target.execute('UPDATE xj2_qa_turn SET result=? WHERE id=?', (json.dumps({'answer': 'target-edited'}), tid))
    history.finish('owner', tid, {'answer': 'source-edited'})
    before = [tuple(row) for row in target.execute('SELECT * FROM xj2_qa_turn')]
    with pytest.raises(migration.MigrationError, match='CONFLICT'):
        transfer()
    assert [tuple(row) for row in target.execute('SELECT * FROM xj2_qa_turn')] == before


def test_dpr11_expired_empty_capabilities_leave_hot_table_in_bounded_batches(tmp_path):
    clock = [1000.0]
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: clock[0])
    with workflow._db() as db:
        db.executemany('INSERT INTO qa_run(nonce,owner,expires) VALUES(?,?,?)',
                       [('expired-' + str(i), 'owner-' + str(i % 3), 10) for i in range(2000)])
    workflow._capability('new-owner', {'capability_secret': 'synthetic'})
    with workflow._db() as db:
        remaining = db.execute('SELECT COUNT(*) FROM qa_run WHERE expires<?', (clock[0],)).fetchone()[0]
    assert 0 < remaining < 2000, 'Maintenance must reclaim expired empty tickets without an unbounded sweep'
    for _ in range(30): workflow._capability('new-owner', {'capability_secret': 'synthetic'})
    with workflow._db() as db:
        assert db.execute('SELECT COUNT(*) FROM qa_run WHERE expires<?', (clock[0],)).fetchone()[0] == 0


def test_dpr11_owner_receipt_recovery_survives_restart_and_other_owner_cleanup(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: 1000000)
    history = QAHistory(tmp_path / 'state/qa-history.db')
    facts = {'action': 'smalltalk', 'as_of': '2026-11-01T10:00:00+08:00', 'raw_audit': 'must-retain-original-fact'}
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',
                   ('original', 'old-owner', 100, 'original-receipt', json.dumps(facts)))
    workflow._capability('different-owner', {'capability_secret': 'synthetic'})
    restarted = QAWorkflow(None, config_path=workflow.path, clock=lambda: 1000001)
    history.restore_receipts('different-owner', restarted)
    assert history.list('different-owner')['items'] == []
    history.restore_receipts('old-owner', restarted)
    history.restore_receipts('old-owner', restarted)
    assert len(history.list('old-owner')['items']) == 1
    # The full raw evidence must survive, even when rendering drops unknown keys.
    with restarted._db() as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        assert any('must-retain-original-fact' in str(tuple(row)) for name in names
                   for row in db.execute('SELECT * FROM "' + name.replace('"', '""') + '"'))


def test_dpr11_hot_table_owner_receipt_and_expiry_lookups_are_indexed(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json')
    with workflow._db() as db:
        plans = [db.execute('EXPLAIN QUERY PLAN ' + query).fetchall() for query in (
            'SELECT nonce FROM qa_run WHERE expires<1 ORDER BY expires LIMIT 50',
            "SELECT nonce FROM qa_run WHERE owner='owner' AND closed=1 AND receipt<>'' ORDER BY expires DESC LIMIT 50")]
    for plan in plans:
        details = ' '.join(str(row[3]) for row in plan).upper()
        assert 'USING' in details and 'INDEX' in details, details
        assert 'TEMP B-TREE' not in details, details


def test_dpr11_nonempty_facts_without_receipt_are_preserved_as_complete_atomic_raw_row(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: 1000000)
    raw = ('incomplete', 'original-owner', 100.0, 3, 0, '', json.dumps({'raw': 'unpublished-facts'}))
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)', raw)
    workflow._capability('other-owner', {'capability_secret': 'synthetic'})
    with workflow._db() as db:
        assert db.execute('SELECT 1 FROM qa_run WHERE nonce=?', (raw[0],)).fetchone() is None
        durable = db.execute('SELECT nonce,owner,expires,used,closed,receipt,facts FROM qa_run_archive WHERE nonce=?', (raw[0],)).fetchone()
        assert tuple(durable) == raw


def test_dpr11_archive_conflict_rolls_back_hot_row_deletion(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: 1000000)
    raw = ('duplicate', 'owner', 100.0, 3, 1, 'receipt', json.dumps({'raw': 'original'}))
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)', raw)
    workflow._capability('other-owner', {'capability_secret': 'synthetic'})
    changed = (*raw[:-1], json.dumps({'raw': 'changed-fact'}))
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)', changed)
    from server.qa_workflow import WorkflowError
    with pytest.raises(WorkflowError, match='CONFLICT'):
        workflow._capability('other-owner', {'capability_secret': 'synthetic'})
    with workflow._db() as db:
        assert tuple(db.execute('SELECT * FROM qa_run WHERE nonce=?', (raw[0],)).fetchone()) == changed
        assert tuple(db.execute('SELECT * FROM qa_run_archive WHERE nonce=?', (raw[0],)).fetchone()) == raw


def test_dpr11_owner_recovery_advances_past_invalid_rows_without_global_import_scan(tmp_path, monkeypatch):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json')
    history = QAHistory(tmp_path / 'state/qa-history.db')
    good = json.dumps({'action': 'smalltalk', 'as_of': '2026-11-01T10:00:00+08:00'})
    with workflow._db() as db:
        db.executemany('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',
            [('owned-' + str(i), 'owner', 100 + i, 'receipt-' + str(i), 'not-json' if i < 80 else good)
             for i in range(140)] +
            [('foreign-' + str(i), 'other-owner', 100 + i, 'foreign-receipt-' + str(i), good) for i in range(200)])
    statements = []
    original = history.db
    @contextmanager
    def traced_db(**kwargs):
        with original(**kwargs) as db:
            db.set_trace_callback(statements.append)
            yield db
    monkeypatch.setattr(history, 'db', traced_db)
    for _ in range(5): history.restore_receipts('owner', workflow)
    with history.db(write=False) as db:
        assert db.execute('SELECT COUNT(*) FROM qa_session WHERE owner=?', ('owner',)).fetchone()[0] == 60
        assert db.execute('SELECT COUNT(*) FROM qa_session WHERE owner=?', ('other-owner',)).fetchone()[0] == 0
    with workflow._db() as db:
        assert db.execute("SELECT COUNT(*) FROM qa_run WHERE facts='not-json'").fetchone()[0] == 80
    imports = [statement.upper() for statement in statements if 'SELECT SOURCE FROM QA_HISTORY_IMPORT' in statement.upper()]
    assert imports and all('WHERE SOURCE IN (' in statement for statement in imports), imports
