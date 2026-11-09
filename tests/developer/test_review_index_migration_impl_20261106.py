import json
import pytest


class Connection:
    def __init__(self):
        self.index = False; self.ddl = 0; self.closed = False
    def select_db(self, name):
        assert name == 'xunjia_business'
    def close(self):
        self.closed = True
    def cursor(self):
        connection = self
        class Cursor:
            def execute(self, sql, params=()):
                self.rows = []
                if sql == 'SELECT DATABASE() AS database_name':
                    self.rows = [{'database_name': 'xunjia_business'}]
                elif 'information_schema.TABLES' in sql:
                    self.rows = [{'TABLE_TYPE': 'BASE TABLE'}]
                elif 'INFORMATION_SCHEMA.STATISTICS' in sql:
                    self.rows = [{'COLUMN_NAME': name, 'NON_UNIQUE': 1, 'SEQ_IN_INDEX': i, 'SUB_PART': None}
                                 for i, name in enumerate(('account_uid', 'peer_uid'), 1)] if connection.index else []
                elif sql.startswith('SHOW CREATE TABLE'):
                    self.rows = [{'Create Table': 'synthetic unchanged schema'}]
                elif sql.startswith('CREATE INDEX idx_xj2_thread_physical ON xj2_thread'):
                    connection.index = True; connection.ddl += 1
                else:
                    raise AssertionError(sql)
            def fetchall(self):return self.rows
            def fetchone(self):return self.rows[0] if self.rows else None
            def close(self):pass
        return Cursor()


def prepare(tmp_path):
    config = tmp_path / 'config'; config.mkdir()
    (config / 'xunjia.env').write_text('XUNJIA_DATABASE_URL=oceanbase://synthetic:synthetic@127.0.0.1:2883/xunjia_business\n')
    (config / 'xunjia.env').chmod(0o600)


def test_explicit_index_migration_is_additive_and_repeatable(tmp_path, monkeypatch):
    from deploy import physical_thread_migration as migration
    prepare(tmp_path); connection = Connection()
    monkeypatch.setattr(migration, 'verify_server', lambda _: None)
    report = migration.run(tmp_path, connect=lambda **_: connection)
    assert report['status'] == 'MIGRATION_REQUIRED' and connection.ddl == 0
    assert not (tmp_path / 'deployments').exists()
    report = migration.run(tmp_path, apply=True, connect=lambda **_: connection)
    assert report['ddl_executed'] is True and connection.ddl == 1
    report = migration.run(tmp_path, apply=True, connect=lambda **_: connection)
    assert report['status'] == 'ALREADY_APPLIED' and connection.ddl == 1


def test_interrupted_missing_index_cannot_blindly_replay_ddl(tmp_path, monkeypatch):
    from deploy import physical_thread_migration as migration
    prepare(tmp_path); connection = Connection()
    monkeypatch.setattr(migration, 'verify_server', lambda _: None)
    migration.run(tmp_path, apply=True, connect=lambda **_: connection)
    connection.index = False
    with pytest.raises(ValueError, match='PREVIOUS_ATTEMPT'):
        migration.run(tmp_path, apply=True, connect=lambda **_: connection)
    assert connection.ddl == 1
