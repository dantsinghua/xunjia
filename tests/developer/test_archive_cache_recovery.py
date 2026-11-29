"""多条历史引用下，验证已入库附件的重建、作用域和完整性。"""
import base64
import hashlib

import pytest

from relay.gateway_paths import CONTRACT, HISTORY_SECONDS
from relay.institution_archive import MediaIntegrityError
from server.retained_archive import InstitutionArchive


def archived_file(tmp_path):
    now = [1700100000]
    archive = InstitutionArchive(tmp_path, clock=lambda: now[0], db_timeout=.15)
    content = b'synthetic attachment for scoped cache restore'
    digest = hashlib.sha256(content).hexdigest()

    def accept(op, **body):
        return archive.accept({'workbench_id': 'desk', 'account_uid': 'account',
                               'payload': {'contract': CONTRACT, 'op': op, **body}})

    accept('media_chunk', sha256=digest, size=len(content), chunks=1, position=0,
           data=base64.b64encode(content).decode('ascii'))
    attachment = {'sha256': digest, 'size': len(content), 'name': 'synthetic.bin', 'state': 'ready'}
    # Both rows reference the content: whichever SQLite visits first, the SELECT has unread rows.
    items = [{'native_id': f'n{i}', 'peer_id': 'peer', 'direction': 'in', 'occurred_at': now[0],
              'type': 'file', 'session_kind': 'private', 'media': [attachment]} for i in range(3)]
    accept('history', items=items)
    assert len(archive.page('desk', 'account')['items']) == 3
    with archive.db() as db:
        assert db.execute('SELECT COUNT(*) FROM ip_native_media_ref').fetchone()[0] == 0
    cache = archive.media('desk', 'account', digest)
    assert cache.read_bytes() == content
    cache.unlink()
    return archive, cache, content, digest, now


def test_recent_history_alone_restores_verified_bytes_after_reopen(tmp_path):
    _, cache, content, digest, now = archived_file(tmp_path)
    archive = InstitutionArchive(tmp_path, clock=lambda: now[0], db_timeout=.15)
    restored = archive.media('desk', 'account', digest)
    assert restored == cache and restored.read_bytes() == content
    assert archive.media('desk', 'account', digest).read_bytes() == content


@pytest.mark.parametrize('workbench,account,expired', [
    ('other-desk', 'account', False), ('desk', 'other-account', False), ('desk', 'account', True),
])
def test_missing_cache_requires_recent_reference_in_exact_scope(tmp_path, workbench, account, expired):
    archive, cache, _, digest, now = archived_file(tmp_path)
    if expired:
        now[0] += HISTORY_SECONDS + 1
    with pytest.raises(LookupError):
        archive.media(workbench, account, digest)
    assert not cache.exists()


def test_mismatched_sqlite_bytes_are_rejected_before_publishing_cache(tmp_path):
    archive, cache, content, digest, _ = archived_file(tmp_path)
    corrupted = bytes([content[0] ^ 1]) + content[1:]
    with archive.db() as db:
        db.execute('UPDATE ip_media_content SET data=? WHERE workbench=? AND account=? AND hash=?',
                   (corrupted, 'desk', 'account', digest))
    with pytest.raises(MediaIntegrityError):
        archive.media('desk', 'account', digest)
    assert not cache.exists()
