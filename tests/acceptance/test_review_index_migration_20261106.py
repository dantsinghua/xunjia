"""Physical peer index acceptance: no real service or database connections."""
from contextlib import nullcontext
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import build_incremental as builder
from deploy import physical_thread_migration as migration
from tests.release.test_incremental_capsule import sample, seal, write, load, installed, FakeManager


ROOT = Path(__file__).resolve().parents[2]
SCHEMA = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
INDEX = ', KEY idx_xj2_thread_physical (account_uid,peer_uid)'


def index_bundles(tmp_path, *, location='thread', extra=''):
    old = sample(tmp_path / 'old', 'base-one', '# old source\n')
    new = sample(tmp_path / 'new', 'target-release', '# new source\n')
    approved = (ROOT / SCHEMA).read_text()
    assert approved.count(INDEX) == 1
    before = approved.replace(INDEX, '')
    if location == 'thread':
        after = approved
    elif location == 'other-table':
        after = before.replace(') ENGINE=InnoDB', INDEX + ') ENGINE=InnoDB', 1)
    else:
        before += '-- frozen comment\n'
        after = before.replace('-- frozen comment', '-- frozen comment' + INDEX)
    write(old, SCHEMA, before)
    write(new, SCHEMA, after + extra)
    for name in ('deploy/physical_thread_migration.py', 'deploy/database_upgrade.py',
                 'sql/oceanbase/006_thread_physical_index.sql'):
        write(new, name, (ROOT / name).read_bytes())
    for name in ('server/negotiation/schema.py', 'server/db.py'):
        write(new, 'app/' + name, (ROOT / name).read_bytes())
    # A realistic prior generator differs only by the approved helper/index.
    old_tree = ast.parse((ROOT / 'server/negotiation/schema.py').read_text())
    old_tree.body = [node for node in old_tree.body if not
                    (isinstance(node, ast.FunctionDef) and node.name == 'migrate_physical_thread_index')]
    for node in ast.walk(old_tree):
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'indexes'
                                               for target in node.targets):
            node.value.elts = [entry for entry in node.value.elts if
                ast.literal_eval(entry) != ('xj2_thread', 'idx_xj2_thread_physical', 'account_uid,peer_uid')]
    write(old, 'app/server/negotiation/schema.py', ast.unparse(old_tree))
    seal(old, 'base-one')
    seal(new, 'target-release')
    return old, new, tmp_path / 'upgrade.py'


@pytest.mark.parametrize('location,extra', [('other-table', ''), ('comment', ''),
    ('thread', 'DROP TABLE xj2_command;\n'), ('thread', 'ALTER TABLE xj2_thread DROP COLUMN peer_uid;\n')])
def test_builder_allows_only_actual_thread_index_not_text_marker_elsewhere(tmp_path, location, extra):
    old, new, output = index_bundles(tmp_path, location=location, extra=extra)
    with pytest.raises(ValueError, match='SCHEMA_CHANGE_REQUIRES_EXPLICIT_MIGRATION'):
        builder.build([old], new, output)
    assert not output.exists()


@pytest.mark.parametrize('failure', [False, True])
def test_index_capsule_migrates_after_real_stop_boundary_before_switch(tmp_path, failure,monkeypatch):
    from tests.release.test_incremental_capsule import set_fixture_control
    set_fixture_control(monkeypatch)
    old, new, output = index_bundles(tmp_path)
    builder.build([old], new, output)
    capsule = load(output)
    assert capsule.CAPSULE['automatic_physical_index_migration'] is True
    payload, prefix, nginx = installed(SimpleNamespace(module=capsule, old=old, root=tmp_path / 'site'))
    old_files = builder.inspect(old)[1]
    for name in capsule.CAPSULE['installed_files']['base-one']:
        source = old / ('app/' + name) if 'app/' + name in old_files else old / name
        write(prefix, 'app/' + name, source.read_bytes())
    ctl = FakeManager(payload, prefix)
    ctl.validate_release = lambda _: {'build_id': 'base-one'}
    ctl.verify_installed = lambda **_: None
    running, events = [True], []
    def stop():
        events.append('stop')
        running[0] = False
    def start():
        events.append('start')
        running[0] = True
    ctl.service = SimpleNamespace(active=lambda: running[0], stop=stop, start=start)
    def migrate(_, *, apply):
        if not apply:
            events.append('check')
            return {'status': 'MIGRATION_REQUIRED', 'ddl_executed': False}
        assert not running[0], 'Never issue index DDL while the prior writer is active'
        events.append('index-ddl')
        if failure:
            raise ValueError('PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST')
        return {'status': 'MIGRATION_VERIFIED', 'ddl_executed': True}
    def install(*, on_stopped):
        try:
            ctl.service.stop()
            on_stopped()
            events.append('switch')
            ctl.service.start()
            return {'release_id': 'new'}
        except BaseException:
            ctl.service.start()
            raise
    ctl.install = install
    kwargs = dict(apply=True, manager_factory=lambda *_: ctl, mount_function=lambda: {},
                  nginx_config=nginx, physical_index_function=migrate)
    if failure:
        with pytest.raises(ValueError, match='OUTCOME_UNKNOWN'):
            capsule.deploy(payload, prefix, **kwargs)
        assert events == ['check', 'stop', 'index-ddl', 'start']
    else:
        assert capsule.deploy(payload, prefix, **kwargs)['database_ddl_executed'] is True
        assert events == ['check', 'stop', 'index-ddl', 'switch', 'start']
    assert running[0] and ctl.service.stop is stop


class SyntheticDatabase:
    """SQL-observable DB boundary; DDL may complete before its ACK is lost."""
    def __init__(self):
        self.database = 'xunjia_business'
        self.version = 'OceanBase 4.3 synthetic'
        self.table_type = 'BASE TABLE'
        self.index = []
        self.ddl = []
        self.failure = None
        self.closed = 0
    def select_db(self, name):
        assert name == 'xunjia_business'
    def close(self):
        self.closed += 1
    def cursor(self):
        db = self
        class Cursor:
            def execute(self, sql, args=()):
                self.rows = []
                if sql == 'SELECT VERSION() AS version':
                    self.rows = [{'version': db.version}]
                elif sql == "SHOW VARIABLES LIKE 'ob_compatibility_mode'":
                    self.rows = [{'Variable_name': 'ob_compatibility_mode', 'Value': 'MYSQL'}]
                elif sql == 'SELECT DATABASE() AS database_name':
                    self.rows = [{'database_name': db.database}]
                elif 'information_schema.TABLES' in sql:
                    self.rows = [{'TABLE_TYPE': db.table_type}] if db.table_type else []
                elif 'INFORMATION_SCHEMA.STATISTICS' in sql:
                    self.rows = [dict(row) for row in db.index]
                elif sql.startswith('SHOW CREATE TABLE'):
                    self.rows = [{'Create Table': 'synthetic original xj2_thread definition'}]
                elif sql == migration.DDL:
                    db.ddl.append(sql)
                    if db.failure != 'before-ddl':
                        db.index = [dict(COLUMN_NAME=name, NON_UNIQUE=1, SEQ_IN_INDEX=i, SUB_PART=None)
                                    for i, name in enumerate(('account_uid', 'peer_uid'), 1)]
                    if db.failure:
                        raise ConnectionError('synthetic lost DDL acknowledgement')
                else:
                    raise AssertionError('Unexpected SQL: ' + sql)
            def fetchone(self):
                return self.rows[0] if self.rows else None
            def fetchall(self):
                return self.rows
            def close(self):
                pass
        return Cursor()


@pytest.fixture
def database(tmp_path):
    prefix = tmp_path / 'isolated-site'
    env = write(prefix, 'config/xunjia.env',
        'XUNJIA_DATABASE_URL=oceanbase://synthetic:synthetic-only@127.0.0.1:2883/xunjia_business\n')
    env.chmod(0o600)
    db = SyntheticDatabase()
    return prefix, db, lambda **_: db


@pytest.mark.parametrize('fault', ['database', 'server', 'view', 'missing-table', 'unique', 'reverse', 'prefix'])
def test_unapproved_database_or_index_shape_fails_before_any_ddl_or_journal(database, fault):
    prefix, db, connect = database
    if fault == 'database':
        db.database = 'unrelated_business'
    elif fault == 'server':
        db.version = 'SQLite synthetic unrelated server'
    elif fault == 'view':
        db.table_type = 'VIEW'
    elif fault == 'missing-table':
        db.table_type = None
    else:
        db.index = [dict(COLUMN_NAME=name, NON_UNIQUE=0 if fault == 'unique' else 1,
                         SEQ_IN_INDEX=i, SUB_PART=10 if fault == 'prefix' else None)
                    for i, name in enumerate(('peer_uid', 'account_uid') if fault == 'reverse'
                                              else ('account_uid', 'peer_uid'), 1)]
    with pytest.raises(ValueError):
        migration.run(prefix, apply=True, connect=connect)
    assert db.ddl == []
    assert not (prefix / 'deployments').exists()
    assert db.closed == 1


def test_readonly_preflight_then_verified_apply_and_repeat_execute_one_additive_ddl(database):
    prefix, db, connect = database
    assert migration.run(prefix, connect=connect)['status'] == 'MIGRATION_REQUIRED'
    assert db.ddl == [] and not (prefix / 'deployments').exists()
    assert migration.run(prefix, apply=True, connect=connect)['status'] == 'MIGRATION_VERIFIED'
    before = list(db.ddl)
    assert migration.run(prefix, apply=True, connect=connect)['status'] == 'ALREADY_APPLIED'
    assert before == db.ddl == [migration.DDL]
    journal = prefix / 'deployments/physical-thread-index/journal.json'
    assert json.loads(journal.read_text())['status'] == 'VERIFIED'
    assert journal.stat().st_mode & 0o777 == 0o600
    assert 'synthetic-only' not in journal.read_text()


@pytest.mark.parametrize('failure', ['before-ddl', 'after-ddl'])
def test_lost_ddl_ack_never_replays_and_only_verified_index_resolves_unknown(database, failure):
    prefix, db, connect = database
    db.failure = failure
    journal = prefix / 'deployments/physical-thread-index/journal.json'
    if failure == 'before-ddl':
        with pytest.raises(ValueError, match='OUTCOME_UNKNOWN'):
            migration.run(prefix, apply=True, connect=connect)
        assert json.loads(journal.read_text())['status'] == 'UNKNOWN'
    else:
        # A fresh session proves the index landed; the lost ACK is not an unknown outcome.
        report = migration.run(prefix, apply=True, connect=connect)
        assert report['status'] == 'MIGRATION_VERIFIED' and report['verified_after_failure'] is True
        assert json.loads(journal.read_text())['status'] == 'VERIFIED'
    assert db.ddl == [migration.DDL]
    db.failure = None
    if failure == 'before-ddl':
        assert migration.run(prefix, connect=connect)['status'] == 'MIGRATION_REQUIRED'
        with pytest.raises(ValueError, match='REQUIRES_RECONCILIATION'):
            migration.run(prefix, apply=True, connect=connect)
        assert json.loads(journal.read_text())['status'] == 'UNKNOWN'
    else:
        assert migration.run(prefix, apply=True, connect=connect)['status'] == 'ALREADY_APPLIED'
        assert json.loads(journal.read_text())['status'] == 'VERIFIED'
    assert db.ddl == [migration.DDL]
