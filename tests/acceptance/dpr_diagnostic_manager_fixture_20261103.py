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
        if kind=='plain-code':raise ValueError('QA_HISTORY_SQLITE_TARGET_CONFLICT')
        if kind=='plain-secret':raise ValueError('oceanbase://synthetic:CONNECTION_PASSWORD_MUST_NOT_LEAK@invalid/xunjia_business')
        if kind=='fake-code':
            class Untrusted(ValueError):code='QA_HISTORY_SQLITE_TARGET_CONFLICT'
            raise Untrusted('SECRET_MESSAGE_MUST_NOT_LEAK')
        if kind=='fake-class':
            fake=type('MigrationError',(ValueError,),{'__module__':'qa_history_migration','code':'QA_HISTORY_SQLITE_TARGET_CONFLICT'})
            raise fake('QA_HISTORY_SQLITE_TARGET_CONFLICT')
        if kind=='controlled-secret':raise migration.MigrationError('QA_HISTORY_PRIVATE_SECRET_MUST_NOT_LEAK')
        if kind=='controlled-connection':raise migration.MigrationError('oceanbase://synthetic:CONNECTION_PASSWORD_MUST_NOT_LEAK@invalid/xunjia_business')
        assert kind=='real-conflict'
        target=sqlite3.connect((self.prefix/'state/target.sqlite').as_uri()+'?mode=ro',uri=True)
        target.row_factory=sqlite3.Row
        def query(connection,statement,args=(),one=False):
            sql=statement.replace('`xunjia_business`.','').replace('%s','?').replace(' FOR UPDATE','')
            cursor=target.execute(sql,args)
            if one:
                row=cursor.fetchone();return dict(row) if row else None
            return [dict(row) for row in cursor.fetchall()]
        def forbidden(*args,**kwargs):raise AssertionError('Preflight cannot mutate source or target')
        migration.query=query;migration.write=forbidden;migration.write_many=forbidden
        try:
            with migration.sqlite_source(self.prefix/'state/qa-history.db') as source:
                migration.transfer(target,source,set(migration.SCHEMA),'synthetic-source',apply=False)
        except migration.MigrationError as exc:
            (self.prefix/'state/exception-origin.json').write_text(json.dumps({
                'module':type(exc).__module__,'type':type(exc).__name__,
                'code':str(exc),'source_module':migration.__file__}))
            raise
        finally:target.close()
        raise AssertionError('Conflicting source must be rejected')
