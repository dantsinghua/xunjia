"""Recover the config-file/DB commit boundary before restoring any transport.

The protected intent contains both file revisions. A precommitted audit fence
is locked by the retirement transaction and by recovery, so a delayed remote
COMMIT cannot be mistaken for an absent commit marker.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid

from .institution_settings import atomic_write


def _sync_parent(path):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ConfigTransition:
    def __init__(self, path, repository, *, lock_dir=None):
        self.path = Path(path)
        self.repository = repository
        self.journal = self.path.with_name('.' + self.path.name + '.transition.json')
        self.lock_dir = Path(lock_dir) if lock_dir is not None else None
        self.lock = (self.lock_dir / (hashlib.sha256(os.fsencode(self.path.absolute())).hexdigest() + '.lock')
                     if self.lock_dir is not None else
                     self.path.with_name('.' + self.path.name + '.transition.lock'))

    @contextmanager
    def locked(self):
        if self.path.parent.resolve()!=self.path.parent.absolute() or self.path.is_symlink():
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE')
        if self.lock.parent.resolve()!=self.lock.parent.absolute():
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE')
        self.lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.lock_dir is not None and self.lock.parent.stat().st_mode & 0o077:
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE')
        fd = os.open(self.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE')
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def prepare(self, owner, before, after):
        if os.path.lexists(self.journal):
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_REQUIRED')
        value = {'id': uuid.uuid4().hex, 'owner': owner,
                 'before': before.decode('utf8'), 'after': after.decode('utf8')}
        value['before_sha256'] = hashlib.sha256(before).hexdigest()
        value['after_sha256'] = hashlib.sha256(after).hexdigest()
        atomic_write(self.journal, json.dumps(value, ensure_ascii=False).encode('utf8'))
        _sync_parent(self.journal)
        with self.repository.db.transaction() as tx:
            tx.execute('INSERT INTO xj2_audit(audit_id,owner_id,kind,entity_id,created_at,data_json) VALUES(?,?,?,?,?,?)',
                       (value['id'],owner,'institution_configuration_transition',value['id'],self.repository.clock(),
                        json.dumps(self._fence(value,'PREPARED'))))
        return value

    @staticmethod
    def _fence(value, phase):
        return {'phase':phase,'before_sha256':value['before_sha256'],
                'after_sha256':value['after_sha256']}

    def _read_fence(self, tx, value):
        suffix=' FOR UPDATE' if tx.mysql else ''
        row=tx.execute('SELECT owner_id,kind,data_json FROM xj2_audit WHERE audit_id=?'+suffix,
                       (value['id'],)).fetchone()
        if row is None:return None
        if row['owner_id']!=value['owner'] or row['kind']!='institution_configuration_transition':
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_CONFLICT')
        result=json.loads(row['data_json'])
        if result not in (self._fence(value,'PREPARED'),self._fence(value,'COMMITTED')):
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_CONFLICT')
        return result['phase']

    def begin(self, tx, value):
        if self._read_fence(tx,value)!='PREPARED':
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_CONFLICT')

    def mark_committed(self, tx, value):
        self.begin(tx,value)
        tx.execute('UPDATE xj2_audit SET data_json=? WHERE audit_id=?',
                   (json.dumps(self._fence(value,'COMMITTED')),value['id']))

    def recover(self):
        if not os.path.lexists(self.journal):
            return None
        try:fd=os.open(self.journal,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except OSError:raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE') from None
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size>1024*1024:
                raise ValueError('INSTITUTION_CONFIG_RECOVERY_UNSAFE')
            value=json.loads(stream.read(1024*1024+1))
        before, after = (value[key].encode('utf8') for key in ('before', 'after'))
        for key, data in (('before', before), ('after', after)):
            if hashlib.sha256(data).hexdigest() != value[key + '_sha256']:
                raise ValueError('INSTITUTION_CONFIG_RECOVERY_CORRUPT')
        current = self.path.read_bytes() if self.path.exists() else b''
        if current not in (before, after):
            raise ValueError('INSTITUTION_CONFIG_RECOVERY_CONFLICT')
        with self.repository.db.transaction() as tx:
            committed=self._read_fence(tx,value)=='COMMITTED'
            selected = after if committed else before
            if selected:atomic_write(self.path, selected)
            else:self.path.unlink(missing_ok=True)
            _sync_parent(self.path)
            self.journal.unlink()
            _sync_parent(self.journal)
        return 'committed' if committed else 'restored'
