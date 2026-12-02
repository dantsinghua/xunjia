"""Shared offline-install rehearsal fixtures for source and packaged release checks."""

def _fixture_restore_receipt(backup, confirmation, port=2881):
    """Model the external backup job without needing a privileged pytest process."""
    from contextlib import contextmanager
    from hashlib import sha256
    import json
    import os
    from types import SimpleNamespace
    from unittest.mock import patch
    import backup_evidence

    database, host = confirmation.split('@')
    source = {'host': host, 'port': port, 'database': database}
    receipt = backup.with_name(backup.name + '.restore.json')
    receipt.write_text(json.dumps({'version': 1, 'source': source, 'result': 'RESTORE_VERIFIED',
        'backup_completed_at': 1, 'restore_verified_at': 2,
        'restored_to': {**source, 'database': database + '_restore_probe'},
        'bytes': backup.stat().st_size, 'sha256': sha256(backup.read_bytes()).hexdigest()}))
    receipt.chmod(0o600)
    original_open = backup_evidence._open_file

    @contextmanager
    def open_fixture(path):
        with original_open(path) as (stream, info):
            if path == receipt and os.geteuid() != 0:
                info = SimpleNamespace(st_uid=0, st_mode=info.st_mode, st_size=info.st_size)
            yield stream, info

    return patch.object(backup_evidence, '_open_file', open_fixture)
