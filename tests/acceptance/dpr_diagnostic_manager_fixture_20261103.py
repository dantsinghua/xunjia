"""Synthetic read-only Manager boundary; actual migration raises the conflict."""
from pathlib import Path
import json
import sqlite3

import qa_history_migration as migration


class Manager:
    def __init__(self,bundle,prefix):
        self.bundle,self.prefix=Path(bundle),Path(prefix)

    def preflight(self):
        kind=(self.prefix/'state/fault-kind').read_text()
        if kind=='plain-code':raise ValueError('QA_HISTORY_DATABASE_IDENTITY_MISMATCH')
        if kind=='plain-secret':raise ValueError('oceanbase://synthetic:CONNECTION_PASSWORD_MUST_NOT_LEAK@invalid/xunjia_business')
        if kind=='fake-code':
            class Untrusted(ValueError):code='QA_HISTORY_DATABASE_IDENTITY_MISMATCH'
            raise Untrusted('SECRET_MESSAGE_MUST_NOT_LEAK')
        if kind=='fake-class':
            fake=type('MigrationError',(ValueError,),{'__module__':'qa_history_migration','code':'QA_HISTORY_DATABASE_IDENTITY_MISMATCH'})
            raise fake('QA_HISTORY_DATABASE_IDENTITY_MISMATCH')
        if kind=='controlled-secret':raise migration.MigrationError('QA_HISTORY_PRIVATE_SECRET_MUST_NOT_LEAK')
        if kind=='controlled-connection':raise migration.MigrationError('oceanbase://synthetic:CONNECTION_PASSWORD_MUST_NOT_LEAK@invalid/xunjia_business')
        assert kind=='real-conflict'
        # Genuine current migration error emitted by the real database-identity preflight.
        migration.query = lambda *args, **kw: {"database_name":"different_synthetic_database"}
        migration.inspect(object())
