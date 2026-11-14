"""UPG01 real SQLite backup interruptions; MySQL API is a synthetic boundary."""
import hashlib
import os
import multiprocessing
from pathlib import Path
import sqlite3

import pytest

from deploy import qa_history_migration as migration


class DatabaseBoundary:
    def select_db(self, *_): pass
    def close(self): pass
    def begin(self): pass
    def commit(self): pass
    def rollback(self): pass


@pytest.fixture
def backup_case(tmp_path, monkeypatch):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config/xunjia.env').write_text('')
    (tmp_path / 'config/xunjia.env').chmod(0o600)
    (tmp_path / 'state').mkdir()
    source = tmp_path / 'state/qa-history.db'
    with sqlite3.connect(source) as db:
        for old in ('qa_session', 'qa_turn'):
            fields = migration.SCHEMA[migration.SOURCE_TABLES[old]]
            columns = ','.join('`' + key + '` ' + ('REAL' if kind == 'double' else 'TEXT')
                + (' PRIMARY KEY' if index == 0 else '')
                for index, (key, (kind, _)) in enumerate(fields.items()))
            db.execute('CREATE TABLE ' + old + '(' + columns + ')')
        db.execute("INSERT INTO qa_session VALUES ('s','owner','retained',1,1)")
    source.chmod(0o600)
    with migration.sqlite_source(source) as db:
        summary = migration.source_summary(db)
    folder = tmp_path / 'deployments/qa-history-migration'
    folder.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(migration, 'connection_options', lambda _: {'host': 'synthetic', 'port': 3306, 'user': 'synthetic'})
    monkeypatch.setattr(migration, 'verify_server', lambda _: None)
    monkeypatch.setattr(migration, 'inspect', lambda _: set(migration.SCHEMA))
    monkeypatch.setattr(migration, 'query', lambda *a, **kw: {'value': 1})
    monkeypatch.setattr(migration, 'verify_writes', lambda _: None)
    monkeypatch.setattr(migration, 'transfer', lambda *a, **kw: {
        'missing_rows': 0, 'unmarked_rows': 0, 'verified_rows': summary['counts']})
    def run(): return migration.run(tmp_path, apply=True, connect=lambda **kw: DatabaseBoundary())
    return source, folder, summary, run


@pytest.mark.parametrize('phase', ['open', 'copy', 'fsync', 'publish'])
def test_interrupted_unpublished_backup_can_retry_without_touching_source(backup_case, monkeypatch, phase):
    source, folder, summary, run = backup_case
    original = hashlib.sha256(source.read_bytes()).hexdigest()
    original_connect, original_fsync, original_replace = sqlite3.connect, os.fsync, os.replace
    original_link = os.link
    injected = []
    class InterruptedCopy(sqlite3.Connection):
        def backup(self, destination, *args, **kwargs):
            if phase == 'copy' and not injected:
                injected.append(phase)
                destination.execute('CREATE TABLE partial_copy(value TEXT)')
                destination.commit()
                raise OSError('synthetic interruption during SQLite copy')
            return super().backup(destination, *args, **kwargs)
    def connect(path, *args, **kwargs):
        if isinstance(path, Path) and path.parent == folder and phase == 'open' and not injected:
            injected.append(phase)
            raise OSError('synthetic interruption before SQLite open')
        return original_connect(path, *args, factory=InterruptedCopy, **kwargs)
    def fsync(fd):
        target = Path(os.readlink('/proc/self/fd/' + str(fd)))
        if phase == 'fsync' and target.parent == folder and 'source-' in target.name and not injected:
            injected.append(phase)
            raise OSError('synthetic interruption before backup fsync')
        return original_fsync(fd)
    def replace(src, dst, *args, **kwargs):
        if phase == 'publish' and Path(dst).parent == folder and Path(dst).name.startswith('source-') and not injected:
            injected.append(phase)
            raise OSError('synthetic interruption before backup publication')
        return original_replace(src, dst, *args, **kwargs)
    def link(src, dst, *args, **kwargs):
        if phase == 'publish' and Path(dst).parent == folder and Path(dst).name.startswith('source-') and not injected:
            injected.append(phase)
            raise OSError('synthetic interruption before backup publication')
        return original_link(src, dst, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(migration.sqlite3, 'connect', connect)
        patch.setattr(migration.os, 'fsync', fsync)
        patch.setattr(migration.os, 'replace', replace)
        patch.setattr(migration.os, 'link', link)
        with pytest.raises(migration.MigrationError): run()
    assert injected == [phase], 'The real backup must cross the selected durability boundary'
    assert not list(folder.glob('source-*.sqlite3')), 'Final names must not expose incomplete backups'
    assert run()['status'] == 'ALREADY_APPLIED'
    assert run()['status'] == 'ALREADY_APPLIED', 'Retry must remain idempotent'
    backups = list(folder.glob('source-*.sqlite3'))
    assert len(backups) == 1
    with migration.sqlite_source(backups[0]) as db:
        assert migration.source_summary(db) == summary
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original


@pytest.mark.parametrize('kind', ['empty', 'foreign-symlink', 'foreign-directory'])
def test_published_corruption_or_foreign_backup_path_remains_fail_closed(backup_case, tmp_path, kind):
    source, folder, summary, run = backup_case
    before = source.read_bytes()
    final = folder / ('source-' + summary['sha256'] + '.sqlite3')
    foreign = tmp_path / 'foreign'
    foreign.write_text('unrelated preserved content')
    if kind == 'empty': final.write_bytes(b'')
    elif kind == 'foreign-symlink': final.symlink_to(foreign)
    else: final.mkdir()
    for _ in range(2):
        with pytest.raises(migration.MigrationError): run()
    assert source.read_bytes() == before
    assert foreign.read_text() == 'unrelated preserved content'
    assert not (folder / 'journal.json').exists()


def test_unowned_temporary_file_is_never_adopted_or_deleted(backup_case):
    _, folder, _, run = backup_case
    foreign = folder / '.source-unowned.tmp'
    foreign.write_bytes(b'unrelated partial data')
    assert run()['status'] == 'ALREADY_APPLIED'
    assert foreign.read_bytes() == b'unrelated partial data'


@pytest.mark.parametrize('phase', ['copy', 'fsync', 'publish'])
def test_process_exit_leaves_only_unpublished_residue_and_retry_succeeds(backup_case, phase):
    """A child exits without finally blocks, unlike the ordinary OSError cases."""
    source, folder, summary, run = backup_case
    before = source.read_bytes()
    def interrupted_child():
        original_connect, original_fsync = sqlite3.connect, os.fsync
        original_link, original_replace = os.link, os.replace
        class InterruptedCopy(sqlite3.Connection):
            def backup(self, destination, *args, **kwargs):
                if phase == 'copy':
                    destination.execute('CREATE TABLE interrupted(value TEXT)')
                    destination.commit()
                    os._exit(79)
                return super().backup(destination, *args, **kwargs)
        def connect(path, *args, **kwargs):
            return original_connect(path, *args, factory=InterruptedCopy, **kwargs)
        def fsync(fd):
            target = Path(os.readlink('/proc/self/fd/' + str(fd)))
            if phase == 'fsync' and target.parent == folder and 'source-' in target.name: os._exit(79)
            return original_fsync(fd)
        def publish(operation, src, dst, *args, **kwargs):
            if phase == 'publish' and Path(dst).parent == folder and Path(dst).name.startswith('source-'): os._exit(79)
            return operation(src, dst, *args, **kwargs)
        sqlite3.connect = connect
        os.fsync = fsync
        os.link = lambda *a, **kw: publish(original_link, *a, **kw)
        os.replace = lambda *a, **kw: publish(original_replace, *a, **kw)
        run()
    process = multiprocessing.get_context('fork').Process(target=interrupted_child)
    process.start()
    process.join(5)
    if process.is_alive():
        process.terminate(); process.join(5)
        pytest.fail('Owned synthetic backup child did not terminate at its fault boundary')
    assert process.exitcode == 79
    assert not list(folder.glob('source-*.sqlite3'))
    assert run()['status'] == 'ALREADY_APPLIED'
    backups = list(folder.glob('source-*.sqlite3'))
    assert len(backups) == 1
    with migration.sqlite_source(backups[0]) as db:
        assert migration.source_summary(db) == summary
    assert source.read_bytes() == before
