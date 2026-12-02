"""In-memory server boundary for testing QA schema provisioning, with a real installation journal."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from deploy import qa_history_migration as migration


def qa_schema_fixture(tmp_path, monkeypatch):
    prefix=tmp_path/'installed'
    (prefix/'config').mkdir(parents=True)
    env=prefix/'config/xunjia.env'
    env.write_text('XUNJIA_DATABASE_URL=oceanbase://synthetic:password@db.test:3306/xunjia_business\n')
    env.chmod(0o600)
    state=SimpleNamespace(present=set(), marker=False, ddl=[], writes=[], fail=None)
    connection=SimpleNamespace(begin=lambda:None, commit=lambda:None, rollback=lambda:None)
    monkeypatch.setattr(migration,'migration_connection',lambda *args,**kw:nullcontext(connection))
    def query(conn,sql,args=(),*,one=False):
        assert conn is connection
        if sql.startswith('SELECT DATABASE()'):return {'database_name':migration.DATABASE}
        if 'information_schema.' in sql:
            schema,table=args
            assert schema==migration.DATABASE
            if table not in state.present:return []
            if 'information_schema.TABLES' in sql:return [{'TABLE_TYPE':'BASE TABLE','TABLE_COLLATION':'utf8mb4_bin'}]
            if 'information_schema.COLUMNS' in sql:
                return [{'COLUMN_NAME':k,'DATA_TYPE':v[0],'CHARACTER_MAXIMUM_LENGTH':v[1],'IS_NULLABLE':'NO','EXTRA':''}
                        for k,v in migration.SCHEMA[table].items()]
            if 'information_schema.STATISTICS' in sql:
                return [{'INDEX_NAME':idx,'NON_UNIQUE':unique,'SEQ_IN_INDEX':i,'COLUMN_NAME':col,'SUB_PART':None}
                        for idx,(unique,cols) in migration.INDEXES[table].items() for i,col in enumerate(cols,1)]
        if sql.startswith('SELECT ') and sql.endswith(' LIMIT 0'):return []
        if sql.startswith('SHOW CREATE TABLE'):return {'Create Table':'synthetic saved shape'}
        if 'SELECT value FROM' in sql and "created_at" in sql:return {'value':1} if state.marker else None
        raise AssertionError('unmodeled read')
    def create(conn,sql):
        assert conn is connection
        table=next(n for n,expected in migration.statements().items() if sql==expected)
        state.ddl.append(table)
        if state.fail:raise state.fail
        state.present.add(table)
    def write(conn,sql,args=()):
        assert conn is connection
        state.writes.append(sql)
        if 'WHERE 1=0' not in sql:
            assert sql.startswith('INSERT INTO '+migration.table('xj2_qa_meta')) and 'created_at' in sql
            state.marker=True
    monkeypatch.setattr(migration,'query',query)
    monkeypatch.setattr(migration,'execute',create)
    monkeypatch.setattr(migration,'write',write)
    return prefix,state
