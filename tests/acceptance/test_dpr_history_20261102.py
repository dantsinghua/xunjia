"""DPR05/11: rollback continuation and durable facts outliving capability TTL."""
import json
import sqlite3
from contextlib import contextmanager

import pytest

from deploy import qa_history_migration as migration
from server.qa_history import QAHistory
from server.qa_workflow import QAWorkflow




def completed(history, owner, sid, request, answer):
    tid, _ = history.claim(owner, sid, request, 'question ' + request)
    history.finish(owner, tid, {'answer': answer})
    return tid


def test_schema_setup_cannot_merge_historical_or_other_owner_turns(tmp_path,monkeypatch):
    from tests.acceptance.qa_schema_fixture import qa_schema_fixture
    prefix, server=qa_schema_fixture(tmp_path,monkeypatch)
    old=QAHistory(prefix/'state/qa-history.db')
    sessions={owner:old.create(owner)['id'] for owner in ('A','B')}
    for owner,sid in sessions.items():
        turn,_=old.claim(owner,sid,'one-request','historical question')
        old.finish(owner,turn,{'text':'historical answer'})
    before={owner:old.read(owner,sid) for owner,sid in sessions.items()}
    assert migration.run(prefix,apply=True)['tables_verified']==4
    assert all('WHERE 1=0' in sql or 'created_at' in sql for sql in server.writes)
    assert {o:old.read(o,sid) for o,sid in sessions.items()}==before
    with pytest.raises(LookupError):old.read('B',sessions['A'])


def test_existing_current_tables_preserve_facts_without_consulting_retired_rows(tmp_path,monkeypatch):
    from tests.acceptance.qa_schema_fixture import qa_schema_fixture
    prefix, server=qa_schema_fixture(tmp_path,monkeypatch)
    server.present.update(migration.SCHEMA);server.marker=True
    history=QAHistory(prefix/'state/qa-history.db')
    sid=history.create('A')['id']
    before=history.read('A',sid)
    assert migration.run(prefix,apply=True)['status']=='ALREADY_APPLIED'
    assert server.ddl==[] and all('WHERE 1=0' in sql for sql in server.writes)
    assert history.read('A',sid)==before


def test_dpr11_expired_empty_capabilities_leave_hot_table_in_bounded_batches(tmp_path):
    clock = [1000.0]
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: clock[0])
    with workflow._db() as db:
        db.executemany('INSERT INTO qa_run(nonce,owner,expires) VALUES(?,?,?)',
                       [('expired-' + str(i), 'owner-' + str(i % 3), 10) for i in range(2000)])
    workflow._capability('new-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
    with workflow._db() as db:
        remaining = db.execute('SELECT COUNT(*) FROM qa_run WHERE expires<?', (clock[0],)).fetchone()[0]
    assert 0 < remaining < 2000, 'Maintenance must reclaim expired empty tickets without an unbounded sweep'
    for _ in range(30): workflow._capability('new-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
    with workflow._db() as db:
        assert db.execute('SELECT COUNT(*) FROM qa_run WHERE expires<?', (clock[0],)).fetchone()[0] == 0


def test_dpr11_owner_receipt_recovery_survives_restart_and_other_owner_cleanup(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: 1000000)
    history = QAHistory(tmp_path / 'state/qa-history.db')
    facts = {'action': 'smalltalk', 'as_of': '2026-11-01T10:00:00+08:00', 'raw_audit': 'must-retain-original-fact'}
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,closed,receipt,facts) VALUES(?,?,?,1,?,?)',
                   ('original', 'old-owner', 100, 'original-receipt', json.dumps(facts)))
    workflow._capability('different-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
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
    workflow._capability('other-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
    with workflow._db() as db:
        assert db.execute('SELECT 1 FROM qa_run WHERE nonce=?', (raw[0],)).fetchone() is None
        durable = db.execute('SELECT nonce,owner,expires,used,closed,receipt,facts FROM qa_run_archive WHERE nonce=?', (raw[0],)).fetchone()
        assert tuple(durable) == raw


def test_dpr11_archive_conflict_rolls_back_hot_row_deletion(tmp_path):
    workflow = QAWorkflow(None, config_path=tmp_path / 'config/qa-workflow.json', clock=lambda: 1000000)
    raw = ('duplicate', 'owner', 100.0, 3, 1, 'receipt', json.dumps({'raw': 'original'}))
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)', raw)
    workflow._capability('other-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
    changed = (*raw[:-1], json.dumps({'raw': 'changed-fact'}))
    with workflow._db() as db:
        db.execute('INSERT INTO qa_run(nonce,owner,expires,used,closed,receipt,facts) VALUES(?,?,?,?,?,?,?)', changed)
    from server.qa_workflow import WorkflowError
    with pytest.raises(WorkflowError, match='CONFLICT'):
        workflow._capability('other-owner', {'revision':'fixture-saved-revision','capability_secret': 'synthetic'})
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
