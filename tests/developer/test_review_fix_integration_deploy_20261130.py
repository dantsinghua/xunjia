"""2026-11-30 deployment integration of the 007 review schema, market indexes and 005 source.

Every database, service and bundle is synthetic; no real deployment command runs.
"""
import ast
import hashlib
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'deploy'))

from deploy import build_incremental as builder
from deploy import database_upgrade as database
from deploy import incremental_database
from deploy import physical_thread_migration as migration
from deploy import qa_history_migration as qa
from deploy import sysutil
from deploy.upgrade_supervisor import apply_budget, RELEASE_APPLY_SECONDS, MIGRATION_APPLY_SECONDS
from server.negotiation.schema import RETIRED_INDEXES, review_indexes
from tests.release.test_incremental_capsule import sample, seal, write, load, installed, FakeManager

SCHEMA = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
GENERATOR = 'server/negotiation/schema.py'
DSN = 'oceanbase://synthetic:synthetic-only@127.0.0.1:2883/xunjia_business'


def pre_review_schema():
    """The current 001 DDL and generator with the 007 delta reversed."""
    text = (ROOT / SCHEMA).read_text()
    for table, keys in builder.REVIEW_KEYS.items():
        for name, columns in keys:
            text = text.replace(', KEY ' + name + ' (' + columns + ')', '', 1)
    for table, keys in builder.RETIRED_KEYS.items():
        start, end = builder._table_statement(text, table)
        text = text[:end] + ''.join(', KEY ' + n + ' (' + c + ')' for n, c in keys) + text[end:]
    start, _ = builder._table_statement(text, builder.REVIEW_TABLE)
    text = text[:start].rstrip() + '\n'
    tree = ast.parse((ROOT / GENERATOR).read_text())
    retired = [(t, n, c) for t, keys in builder.RETIRED_KEYS.items() for n, c in keys]
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'TABLES' for t in node.targets):
            node.value.elts = [e for e in node.value.elts if ast.literal_eval(e) != builder.REVIEW_TABLE]
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'indexes' for t in node.targets):
            added = {(t, n, c) for t, n, c in review_indexes()}
            node.value.elts = [e for e in node.value.elts if ast.literal_eval(e) not in added]
            node.value.elts += [ast.parse(repr(entry)).body[0].value for entry in retired]
    return text, ast.unparse(tree)


def review_bundles(tmp_path, *, extra=''):
    old = sample(tmp_path / 'old', 'base-one', '# old source\n')
    new = sample(tmp_path / 'new', 'target-release', '# new source\n')
    before, generator = pre_review_schema()
    write(old, SCHEMA, before)
    write(old, 'app/' + GENERATOR, generator)
    write(new, SCHEMA, (ROOT / SCHEMA).read_text() + extra)
    for name in ('deploy/physical_thread_migration.py', 'deploy/database_upgrade.py', builder.REVIEW_MIGRATION):
        write(new, name, (ROOT / name).read_bytes())
    for name in (GENERATOR, 'server/db.py'):
        write(new, 'app/' + name, (ROOT / name).read_bytes())
    seal(old, 'base-one')
    seal(new, 'target-release')
    return old, new, tmp_path / 'upgrade.py'


# 1a. The builder recognizes exactly the reviewed 007 delta.

def test_review_schema_capsule_builds_and_declares_the_explicit_migration(tmp_path):
    old, new, output = review_bundles(tmp_path)
    assert builder.compatible_review_schema(old, new)
    assert not builder.compatible_physical_index(old, new)
    builder.build([old], new, output)
    capsule = load(output).CAPSULE
    assert capsule['automatic_review_schema_migration'] is True
    assert capsule['review_schema_migration']['path'] == builder.REVIEW_MIGRATION
    assert capsule['review_schema_migration']['retired_indexes'] == ['idx_xj2_quote_current', 'idx_xj2_reply_job']
    assert 'automatic_physical_index_migration' not in capsule
    assert capsule['installed_files']['base-one']


@pytest.mark.parametrize('extra', ['DROP TABLE xj2_command;\n', 'ALTER TABLE xj2_thread DROP COLUMN peer_uid;\n',
                                   'CREATE INDEX idx_other ON xj2_thread (peer_uid);\n'])
def test_review_builder_rejects_anything_beyond_the_reviewed_delta(tmp_path, extra):
    old, new, output = review_bundles(tmp_path, extra=extra)
    with pytest.raises(ValueError, match='SCHEMA_CHANGE_REQUIRES_EXPLICIT_MIGRATION'):
        builder.build([old], new, output)
    assert not output.exists()


def test_review_builder_requires_007_to_match_the_target_quarantine_ddl(tmp_path):
    old, new, output = review_bundles(tmp_path)
    write(new, builder.REVIEW_MIGRATION, (ROOT / builder.REVIEW_MIGRATION).read_text().replace('VARCHAR(160) NOT NULL,', 'TEXT,', 1))
    seal(new, 'target-release')
    assert not builder.compatible_review_schema(old, new)
    with pytest.raises(ValueError, match='SCHEMA_CHANGE_REQUIRES_EXPLICIT_MIGRATION'):
        builder.build([old], new, output)


# 1b. The capsule runs 007 at the Manager stop boundary, after 006.

def site(tmp_path, capsule):
    payload, prefix, nginx = installed(SimpleNamespace(module=capsule, old=tmp_path / 'old', root=tmp_path / 'site'))
    old = tmp_path / 'old'
    old_files = builder.inspect(old)[1]
    for name in capsule.CAPSULE['installed_files']['base-one']:
        source = old / ('app/' + name) if 'app/' + name in old_files else old / name
        write(prefix, 'app/' + name, source.read_bytes())
    ctl = FakeManager(payload, prefix)
    ctl.validate_release = lambda _: {'build_id': 'base-one'}
    ctl.verify_installed = lambda **_: None
    return payload, prefix, nginx, ctl


@pytest.mark.parametrize('failure', [False, True])
def test_review_migration_runs_after_physical_index_at_the_real_stop_boundary(tmp_path, failure,monkeypatch):
    from tests.release.test_incremental_capsule import set_fixture_control
    set_fixture_control(monkeypatch)
    old, new, output = review_bundles(tmp_path)
    builder.build([old], new, output)
    capsule = load(output)
    capsule.CAPSULE['automatic_physical_index_migration'] = True
    payload, prefix, nginx, ctl = site(tmp_path, capsule)
    running, events = [True], []
    def stop():
        events.append('stop'); running[0] = False
    def start():
        events.append('start'); running[0] = True
    ctl.service = SimpleNamespace(active=lambda: running[0], stop=stop, start=start)
    def migration_double(name):
        def migrate(_, *, apply):
            if not apply:
                events.append('check-' + name)
                return {'status': 'MIGRATION_REQUIRED', 'ddl_executed': False}
            assert not running[0], 'DDL only while the prior writer is stopped'
            events.append(name)
            if failure and name == 'review':
                raise migration.MigrationError('PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST')
            return {'status': 'MIGRATION_VERIFIED', 'ddl_executed': True}
        return migrate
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
    kwargs = dict(apply=True, manager_factory=lambda *_: ctl, mount_function=lambda: {}, nginx_config=nginx,
                  physical_index_function=migration_double('physical'), review_schema_function=migration_double('review'))
    if failure:
        with pytest.raises(ValueError, match='OUTCOME_UNKNOWN'):
            capsule.deploy(payload, prefix, **kwargs)
        assert events == ['check-physical', 'check-review', 'stop', 'physical', 'review', 'start']
    else:
        report = capsule.deploy(payload, prefix, **kwargs)
        assert report['database_ddl_executed'] is True and report['review_schema']['status'] == 'MIGRATION_VERIFIED'
        assert events == ['check-physical', 'check-review', 'stop', 'physical', 'review', 'switch', 'start']
    assert running[0]


def test_review_and_market_flags_require_driver_and_extend_the_apply_budget(tmp_path):
    capsule = tmp_path / 'upgrade.py'
    capsule.write_text('CAPSULE = ' + repr({'automatic_review_schema_migration': True,
                                           'automatic_quote_index_migration': True}) + '\n')
    assert apply_budget(capsule) == (RELEASE_APPLY_SECONDS+1900) + 3 * MIGRATION_APPLY_SECONDS
    source = (ROOT / 'deploy/incremental.py').read_text()
    assert "'automatic_review_schema_migration'" in source and "'automatic_quote_index_migration'" in source


# 1c. Fresh installation already contains the 007 objects.

def test_fresh_plan_creates_quarantine_and_review_indexes_without_retired_ones():
    plan = database.plan_fresh({'database_exists': False, 'objects': [], 'external_references': [],
                                'routines': [], 'events': []})
    sql = '\n'.join(step['sql'] for step in plan['steps'])
    assert 'CREATE TABLE IF NOT EXISTS `xunjia_business`.`xj2_inbound_quarantine`' in sql
    for table, name, columns in review_indexes():
        assert 'KEY ' + name + ' (' + columns + ')' in sql
    for _, name in RETIRED_INDEXES:
        assert name not in sql


# 1d. Synthetic OceanBase boundary for 006/007/market migrations.

class Database:
    """Tracks tables/indexes from DDL; a DDL may land before its acknowledgement is lost."""
    def __init__(self, *, tables=(), indexes=None, columns=None):
        self.tables = set(tables)
        self.indexes = dict(indexes or {})
        self.columns = columns or {}
        self.ddl = []
        self.fail = None
        self.closed = 0

    def select_db(self, name):
        assert name == 'xunjia_business'

    def close(self):
        self.closed += 1

    def run_ddl(self, sql):
        self.ddl.append(sql)
        mode, at = self.fail or (None, None)
        if mode == 'missing' and len(self.ddl) >= at:
            raise TimeoutError('client read timeout before the server applied DDL')
        created = re.match(r'CREATE TABLE IF NOT EXISTS (\w+) \(', sql)
        index = re.match(r'CREATE INDEX `?(\w+)`? ON (?:`xunjia_business`\.)?`?(\w+)`? \((.*)\)$', sql)
        dropped = re.match(r'DROP INDEX (\w+) ON (\w+)$', sql)
        if created:
            self.tables.add(created[1])
            for name, columns in re.findall(r'KEY (\w+) \(([^)]*)\)', sql):
                self.indexes[(created[1], name)] = columns.split(',')
        elif index:
            self.indexes[(index[2], index[1])] = [c.strip('`') for c in index[3].split(',')]
        elif dropped:
            del self.indexes[(dropped[2], dropped[1])]
        else:
            raise AssertionError(sql)
        if mode == 'landed' and len(self.ddl) >= at:
            raise TimeoutError('client read timeout after the server applied DDL')

    def cursor(self):
        db = self
        class Cursor:
            rowcount = 0
            def execute(self, sql, args=()):
                self.rows = []
                if 'FROM INFORMATION_SCHEMA.COLUMNS' in sql.upper() and 'CHARACTER_MAXIMUM_LENGTH' in sql.upper():
                    fields = [('quarantine_id','varchar',64,False), ('owner_id','varchar',160,False),
                        ('workbench_id','varchar',160,True), ('account_uid','varchar',80,True),
                        ('peer_uid','varchar',160,True), ('target_event_id','varchar',160,True),
                        ('state','varchar',24,False), ('reason','varchar',160,False),
                        ('envelope_hash','varchar',64,False), ('envelope_json','longtext',None,False),
                        ('attempts','bigint',None,False), ('created_at','double',None,False),
                        ('updated_at','double',None,False)]
                    self.rows = [{'COLUMN_NAME': k, 'DATA_TYPE': t, 'CHARACTER_MAXIMUM_LENGTH': size,
                                  'IS_NULLABLE': 'YES' if nullable else 'NO'}
                                 for k,t,size,nullable in fields if args[-1] in db.tables]
                    return
                if 'FROM INFORMATION_SCHEMA.STATISTICS' in sql.upper() and 'NON_UNIQUE=0' in sql.upper():
                    self.rows = [{'INDEX_NAME': key, 'COLUMN_NAME': field, 'SUB_PART': None}
                                 for key, field in [('PRIMARY','quarantine_id'), ('owner_id','owner_id'), ('owner_id','envelope_hash')]
                                 if args[-1] in db.tables]
                    return
                if sql == 'SELECT VERSION() AS version':
                    self.rows = [{'version': '5.7.25-OceanBase-v4.3.5'}]
                elif sql == "SHOW VARIABLES LIKE 'ob_compatibility_mode'":
                    self.rows = [{'Value': 'MYSQL'}]
                elif sql == 'SELECT DATABASE() AS database_name':
                    self.rows = [{'database_name': 'xunjia_business'}]
                elif 'INFORMATION_SCHEMA.TABLES' in sql.upper():
                    self.rows = [{'TABLE_TYPE': 'BASE TABLE'}] if args[-1] in db.tables else []
                elif 'INFORMATION_SCHEMA.COLUMNS' in sql.upper():
                    self.rows = [{'COLUMN_NAME': c} for c in db.columns.get(args[-1], ())]
                elif 'INFORMATION_SCHEMA.STATISTICS' in sql.upper():
                    columns = db.indexes.get((args[-2], args[-1]), [])
                    self.rows = [{'COLUMN_NAME': c, 'NON_UNIQUE': 1, 'SEQ_IN_INDEX': i, 'SUB_PART': None}
                                 for i, c in enumerate(columns, 1)]
                elif sql.startswith('SHOW CREATE TABLE'):
                    self.rows = [{'Create Table': 'synthetic original definition'}]
                else:
                    db.run_ddl(sql)
            def fetchall(self):
                return self.rows
            def fetchone(self):
                return self.rows[0] if self.rows else None
            def close(self):
                pass
        return Cursor()


def prefix_for(tmp_path):
    prefix = tmp_path / 'isolated-site'
    write(prefix, 'config/xunjia.env', 'XUNJIA_DATABASE_URL=' + DSN + '\n').chmod(0o600)
    return prefix


def pre_review_database():
    from server.negotiation.schema import statements, TABLES
    indexes = {(t, n): c.split(',') for t, n, c in statements(index_definitions=True)
               if n not in {name for _, name, _ in review_indexes()}}
    indexes.update({('xj2_quote', 'idx_xj2_quote_current'): ['member_id', 'side', 'revision'],
                    ('xj2_reply_job', 'idx_xj2_reply_job'): ['state', 'lease_until']})
    return Database(tables=[t for t in TABLES if t != 'xj2_inbound_quarantine'], indexes=indexes)


def journal(prefix, name):
    return json.loads((prefix / 'deployments' / name / 'journal.json').read_text())


def test_review_migration_is_read_only_by_default_then_applies_once_and_repeats_idempotently(tmp_path):
    prefix, db = prefix_for(tmp_path), pre_review_database()
    check = migration.run_review(prefix, connect=lambda **_: db)
    assert check['status'] == 'MIGRATION_REQUIRED' and db.ddl == []
    assert set(check['pending']) == {'xj2_inbound_quarantine', 'idx_xj2_message_target', 'idx_xj2_audit_entity',
                                     'idx_xj2_cmd_expiry', 'idx_xj2_reset_state', 'idx_xj2_quote_current', 'idx_xj2_reply_job'}
    assert not (prefix / 'deployments').exists()
    report = migration.run_review(prefix, apply=True, connect=lambda **_: db)
    assert report['status'] == 'MIGRATION_VERIFIED' and report['verified_after_failure'] is False
    assert len(db.ddl) == 7 and journal(prefix, 'review-schema-007')['status'] == 'VERIFIED'
    assert migration.review_landed(db)
    assert migration.run_review(prefix, apply=True, connect=lambda **_: db)['status'] == 'ALREADY_APPLIED'
    assert len(db.ddl) == 7


def test_review_ddl_timeout_after_landing_is_verified_on_a_fresh_session(tmp_path):
    prefix, db = prefix_for(tmp_path), pre_review_database()
    db.fail = ('landed', 7)
    report = migration.run_review(prefix, apply=True, connect=lambda **_: db)
    assert report['status'] == 'MIGRATION_VERIFIED' and report['verified_after_failure'] is True
    record = journal(prefix, 'review-schema-007')
    assert record['status'] == 'VERIFIED' and record['verified_after_failure'] is True
    db.fail = None
    assert migration.run_review(prefix, apply=True, connect=lambda **_: db)['status'] == 'ALREADY_APPLIED'
    assert len(db.ddl) == 7


@pytest.mark.parametrize('mode,at', [('missing', 3), ('landed', 2)])
def test_review_ddl_timeout_without_proof_stays_unknown_and_is_never_replayed(tmp_path, mode, at):
    prefix, db = prefix_for(tmp_path), pre_review_database()
    db.fail = (mode, at)
    with pytest.raises(migration.MigrationError, match='PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST'):
        migration.run_review(prefix, apply=True, connect=lambda **_: db)
    assert journal(prefix, 'review-schema-007')['status'] == 'UNKNOWN'
    attempted = len(db.ddl)
    db.fail = None
    with pytest.raises(migration.MigrationError, match='PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION'):
        migration.run_review(prefix, apply=True, connect=lambda **_: db)
    assert len(db.ddl) == attempted


def test_physical_index_timeout_uses_index_exists_on_a_fresh_session(tmp_path):
    prefix = prefix_for(tmp_path)
    db = Database(tables=['xj2_thread'])
    db.fail = ('landed', 1)
    report = migration.run(prefix, apply=True, connect=lambda **_: db)
    assert report['status'] == 'MIGRATION_VERIFIED' and report['index_verified'] is True
    assert journal(prefix, 'physical-thread-index')['status'] == 'VERIFIED'
    prefix = prefix_for(tmp_path / 'second')
    db = Database(tables=['xj2_thread'])
    db.fail = ('missing', 1)
    with pytest.raises(migration.MigrationError, match='OUTCOME_UNKNOWN'):
        migration.run(prefix, apply=True, connect=lambda **_: db)
    assert journal(prefix, 'physical-thread-index')['status'] == 'UNKNOWN'


@pytest.mark.parametrize('landed', [True, False])
def test_reply_column_timeout_is_settled_only_by_a_fresh_column_check(tmp_path, monkeypatch, landed):
    prefix = prefix_for(tmp_path)
    state = SimpleNamespace(reply=False)
    connection = SimpleNamespace(select_db=lambda name: None, close=lambda: None)
    monkeypatch.setattr(incremental_database, 'verify_server', lambda _: None)
    monkeypatch.setattr(incremental_database, 'inspect', lambda _: state.reply)
    def execute(_, sql):
        state.reply = landed
        raise TimeoutError('client read timeout')
    monkeypatch.setattr(incremental_database, 'execute', execute)
    monkeypatch.setattr(incremental_database, 'query', lambda *a, **k: {'Create Table': 'synthetic'})
    if landed:
        report = incremental_database.run(prefix, apply=True, connect=lambda **_: connection)
        assert report['status'] == 'MIGRATION_VERIFIED' and report['verified_after_failure'] is True
        assert journal(prefix, 'reply-migration')['status'] == 'VERIFIED'
    else:
        with pytest.raises(incremental_database.MigrationError, match='OUTCOME_UNKNOWN'):
            incremental_database.run(prefix, apply=True, connect=lambda **_: connection)
        assert journal(prefix, 'reply-migration')['status'] == 'UNKNOWN'


# 1e. Database names come from sysutil; journal identities stay byte-identical.

def test_migration_modules_share_the_single_database_name_and_keep_journal_identities():
    assert migration.DATABASE is sysutil.DATABASE and incremental_database.DATABASE is sysutil.DATABASE
    assert incremental_database.DDL == 'ALTER TABLE `xunjia_business`.`xj2_message` ADD COLUMN `reply_json` LONGTEXT NULL'
    assert migration.DDL == 'CREATE INDEX idx_xj2_thread_physical ON xj2_thread (account_uid,peer_uid)'
    for name in ('physical_thread_migration.py', 'incremental_database.py'):
        assert "'xunjia_business'" not in (ROOT / 'deploy' / name).read_text()


# 2. 005 names no database; execution remains qualified and its journal hash is unchanged.

def test_qa_history_source_is_unqualified_but_execution_targets_only_the_verified_database(tmp_path, monkeypatch):
    source = (ROOT / 'sql/oceanbase/005_qa_history.sql').read_text()
    assert 'xunjia_business' not in source
    statements = qa.statements()
    for name, sql in statements.items():
        assert sql.startswith('CREATE TABLE IF NOT EXISTS `xunjia_business`.`' + name + '` (')
    assert hashlib.sha256(qa.encoded(statements).encode()).hexdigest() == \
        '7c6e07b03f48be0d36dc26314901ca7faad4410b6084f61a3d9c1ce41ae31908'
    fake = tmp_path / 'deploy/qa_history_migration.py'
    write(fake.parent.parent, 'sql/oceanbase/005_qa_history.sql',
          source.replace('`xj2_qa_meta`', '`other_db`.`xj2_qa_meta`', 1))
    monkeypatch.setattr(qa, '__file__', str(fake))
    with pytest.raises(qa.MigrationError, match='QA_HISTORY_SCHEMA_SOURCE_INVALID'):
        qa.statements()


# 3. Market (qb_live_best_quote) indexes on existing installations.

QUOTE_COLUMNS = {'qb_live_best_quote': ['id', 'bond_uni_code', 'cnbd_date', 'update_time', 'quote_key', 'seq_ns']}


def test_market_index_declarations_match_the_collector_sources():
    schema = (ROOT / 'collector/schema_qb_live.sql').read_text()
    script = (ROOT / 'collector/migrate_qb_live_indexes.sql').read_text()
    for table, name, columns in database.QB_INDEXES:
        assert 'KEY ' + name + ' (' + ', '.join(columns) + ')' in schema
        assert "ALTER TABLE " + table + " ADD KEY " + name + " (" + ', '.join(columns) + ")" in script


def test_market_indexes_are_not_applicable_without_the_table(tmp_path):
    prefix, db = prefix_for(tmp_path), Database(tables=['xj2_thread'])
    assert migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)['status'] == 'NOT_APPLICABLE'
    assert db.ddl == [] and not (prefix / 'deployments').exists()


def test_market_indexes_apply_once_and_repeat_idempotently(tmp_path):
    prefix = prefix_for(tmp_path)
    db = Database(tables=['qb_live_best_quote'], columns=QUOTE_COLUMNS,
                  indexes={('qb_live_best_quote', 'idx_update_time'): ['update_time']})
    check = migration.run_quote_indexes(prefix, connect=lambda **_: db)
    assert check['status'] == 'MIGRATION_REQUIRED' and check['pending'] == ['idx_bond_cnbd_time'] and db.ddl == []
    report = migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)
    assert report['status'] == 'MIGRATION_VERIFIED'
    assert db.ddl == ['CREATE INDEX `idx_bond_cnbd_time` ON `xunjia_business`.`qb_live_best_quote` '
                      '(`bond_uni_code`,`cnbd_date`,`update_time`)']
    assert migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)['status'] == 'ALREADY_APPLIED'
    assert len(db.ddl) == 1 and journal(prefix, 'quote-indexes')['status'] == 'VERIFIED'


@pytest.mark.parametrize('fault', ['incompatible', 'columns'])
def test_market_index_shape_faults_stop_before_any_ddl(tmp_path, fault):
    prefix = prefix_for(tmp_path)
    columns = QUOTE_COLUMNS if fault != 'columns' else {'qb_live_best_quote': ['id', 'update_time']}
    indexes = {('qb_live_best_quote', 'idx_update_time'): ['bond_uni_code']} if fault == 'incompatible' else {}
    db = Database(tables=['qb_live_best_quote'], columns=columns, indexes=indexes)
    code = 'QUOTE_INDEX_INCOMPATIBLE' if fault == 'incompatible' else 'QUOTE_INDEX_COLUMNS_MISSING'
    with pytest.raises(migration.MigrationError, match=code):
        migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)
    assert db.ddl == [] and not (prefix / 'deployments').exists()


@pytest.mark.parametrize('mode', ['landed', 'missing'])
def test_market_index_timeout_is_verified_only_when_both_indexes_exist(tmp_path, mode):
    prefix = prefix_for(tmp_path)
    db = Database(tables=['qb_live_best_quote'], columns=QUOTE_COLUMNS)
    db.fail = (mode, 2)
    if mode == 'landed':
        report = migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)
        assert report['status'] == 'MIGRATION_VERIFIED' and report['verified_after_failure'] is True
        assert journal(prefix, 'quote-indexes')['status'] == 'VERIFIED'
    else:
        with pytest.raises(migration.MigrationError, match='OUTCOME_UNKNOWN'):
            migration.run_quote_indexes(prefix, apply=True, connect=lambda **_: db)
        assert journal(prefix, 'quote-indexes')['status'] == 'UNKNOWN'
    assert len(db.ddl) == 2


def test_capsule_with_market_index_file_declares_the_automatic_migration(tmp_path):
    old = sample(tmp_path / 'old', 'base-one', '# old source\n')
    new = sample(tmp_path / 'new', 'target-release', '# new source\n')
    for name in ('deploy/physical_thread_migration.py', 'deploy/database_upgrade.py'):
        write(new, name, (ROOT / name).read_bytes())
    write(new, builder.QUOTE_INDEX_MIGRATION, (ROOT / 'collector/migrate_qb_live_indexes.sql').read_bytes())
    seal(new, 'target-release')
    output = tmp_path / 'upgrade.py'
    builder.build([old], new, output)
    capsule = load(output).CAPSULE
    assert capsule['automatic_quote_index_migration'] is True
    assert capsule['quote_index_migration']['table'] == 'qb_live_best_quote'
