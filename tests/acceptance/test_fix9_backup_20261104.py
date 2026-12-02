"""Retired SQLite backup/import files must never be opened by the QA schema migration."""
import hashlib
import sqlite3

import pytest

from deploy import qa_history_migration as migration
from tests.acceptance.qa_schema_fixture import qa_schema_fixture


@pytest.mark.parametrize('archive_kind',['healthy','malformed','unpublished','foreign-link'])
@pytest.mark.parametrize('apply',[False,True])
def test_retired_history_archives_never_participate_in_cutover(tmp_path,monkeypatch,archive_kind,apply):
    prefix, db=qa_schema_fixture(tmp_path,monkeypatch)
    root=prefix/'state';root.mkdir()
    foreign=tmp_path/'foreign.db';foreign.write_bytes(b'synthetic independent archive')
    source=root/'qa-history.db'
    import_folder=prefix/'deployments'/'qa-history-migration';import_folder.mkdir(parents=True,mode=0o700)
    if archive_kind=='healthy':
        with sqlite3.connect(source) as sql:
            sql.execute('CREATE TABLE qa_turn(owner TEXT,answer TEXT)')
            sql.execute('INSERT INTO qa_turn VALUES(?,?)',('private-owner','synthetic history'))
    elif archive_kind=='malformed':source.write_bytes(b'incomplete historical database')
    elif archive_kind=='foreign-link':source.symlink_to(foreign)
    else:(import_folder/'sqlite-backup.incomplete').write_bytes(b'incomplete past backup')
    old=[p for p in (source,foreign,import_folder/'sqlite-backup.incomplete') if p.exists()]
    before={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in old}
    def unexpected_open(*args,**kwargs):raise AssertionError('schema installation opened a retired history store')
    monkeypatch.setattr(sqlite3,'connect',unexpected_open)
    report=migration.run(prefix,apply=apply)
    assert report['status']==('MIGRATION_VERIFIED' if apply else 'MIGRATION_REQUIRED')
    assert set(db.ddl)==({'xj2_qa_session','xj2_qa_turn','xj2_qa_meta','xj2_qa_import'} if apply else set())
    assert before=={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in old}
    if archive_kind=='foreign-link':assert source.is_symlink()


def test_successful_schema_recheck_never_recreates_a_backup_or_replays_ddl(tmp_path,monkeypatch):
    prefix,db=qa_schema_fixture(tmp_path,monkeypatch)
    assert migration.run(prefix,apply=True)['tables_verified']==4
    first=db.ddl.copy()
    assert migration.run(prefix,apply=True)['status']=='ALREADY_APPLIED'
    assert db.ddl==first and len(first)==4
    assert not (prefix/'state/qa-history.db').exists()


def test_unconfirmed_ddl_keeps_original_attempt_and_never_replays(tmp_path,monkeypatch):
    import json
    prefix,db=qa_schema_fixture(tmp_path,monkeypatch)
    db.fail=TimeoutError('synthetic unconfirmed response')
    monkeypatch.setattr(migration,'landed_after_failure',lambda options,connect,verify,check:False)
    with pytest.raises(migration.MigrationError,match='QA_HISTORY_DDL_OUTCOME_UNKNOWN'):
        migration.run(prefix,apply=True)
    journal=prefix/'deployments/qa-history-migration/journal.json'
    steps=json.loads(journal.read_bytes())['steps']
    assert len(steps)==1 and next(iter(steps.values()))['status']=='UNKNOWN'
    db.fail=None
    with pytest.raises(migration.MigrationError,match='QA_HISTORY_DDL_REQUIRES_DBA_RECONCILIATION'):
        migration.run(prefix,apply=True)
    assert len(db.ddl)==1 and not db.present


def test_schema_verification_requires_writes_after_ddl_and_can_resume_without_reexecution(tmp_path,monkeypatch):
    import json
    prefix,db=qa_schema_fixture(tmp_path,monkeypatch)
    write=migration.write
    def denied(*args,**kwargs):raise PermissionError('synthetic write gate')
    monkeypatch.setattr(migration,'write',denied)
    with pytest.raises(PermissionError):
        migration.run(prefix,apply=True)
    journal=prefix/'deployments/qa-history-migration/journal.json'
    assert json.loads(journal.read_bytes())['status']=='METADATA_WRITE_NOT_CONFIRMED'
    assert not db.marker and len(db.ddl)==4
    monkeypatch.setattr(migration,'write',write)
    assert migration.run(prefix,apply=True)['write_privileges_verified']
    assert db.marker and len(db.ddl)==4
