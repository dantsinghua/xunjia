"""Short transactions on OceanBase/MySQL; SQLite is explicit for local tests."""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
from urllib.parse import unquote, urlsplit

_WRITE = re.compile(r"\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", re.I)


class Transaction:
    def __init__(self, connection, mysql: bool):
        self.connection = connection
        self.mysql = mysql
        self.changed_rows = 0

    def execute(self, sql: str, parameters=()):
        if self.mysql:
            cursor = self.connection.cursor()
            cursor.execute(sql.replace("?", "%s"), parameters)
        else:
            cursor = self.connection.execute(sql, parameters)
        if _WRITE.match(sql) and cursor.rowcount > 0:
            self.changed_rows += cursor.rowcount
        return cursor


class ConnectionPool:
    """Bounded MySQL connections; a connection is reused only after a clean commit/rollback."""
    IN_TRANSACTION = 1  # MySQL SERVER_STATUS_IN_TRANS

    def __init__(self, connect, *, max_connections=16, max_idle_seconds=300, acquire_timeout=10, clock=time.monotonic):
        if type(max_connections) is not int or not 1 <= max_connections <= 128:
            raise ValueError("数据库连接池上限无效")
        self._connect, self._clock = connect, clock
        self.max_idle_seconds, self.acquire_timeout = max_idle_seconds, acquire_timeout
        self._slots = threading.BoundedSemaphore(max_connections)
        self._idle = queue.LifoQueue()

    @staticmethod
    def _close(connection):
        try:
            connection.close()
        except Exception:
            pass

    def acquire(self):
        if not self._slots.acquire(timeout=self.acquire_timeout):
            raise RuntimeError("DATABASE_POOL_EXHAUSTED")
        try:
            while True:
                try:
                    connection, returned = self._idle.get_nowait()
                except queue.Empty:
                    return self._connect()
                if self._clock() - returned > self.max_idle_seconds:
                    self._close(connection)
                    continue
                try:
                    connection.ping(reconnect=False)
                except Exception:
                    self._close(connection)
                    continue
                return connection
        except BaseException:
            self._slots.release()
            raise

    def release(self, connection, *, healthy):
        try:
            if healthy and getattr(connection, "server_status", 0) & self.IN_TRANSACTION:
                try:
                    connection.rollback()
                except Exception:
                    healthy = False
                else:
                    healthy = not getattr(connection, "server_status", 0) & self.IN_TRANSACTION
            if healthy:
                self._idle.put((connection, self._clock()))
            else:
                self._close(connection)
        finally:
            self._slots.release()

    def close(self):
        while True:
            try:
                connection, _ = self._idle.get_nowait()
            except queue.Empty:
                return
            self._close(connection)


class Database:
    def close(self):
        if self._pool is not None:
            self._pool.close()

    def __init__(self, url: str, *, max_connections=16, max_idle_seconds=300):
        self.mysql = url.startswith(("mysql://", "oceanbase://"))
        self._lock = threading.RLock()
        self._atomic = threading.local()
        self._memory = None
        self._pool = None
        if self.mysql:
            parsed = urlsplit(url)
            if not parsed.hostname or not parsed.path.strip("/"):
                raise ValueError("业务数据库配置无效")
            self._options = dict(host=parsed.hostname, port=parsed.port or 3306,
                                 user=unquote(parsed.username or ""), password=unquote(parsed.password or ""),
                                 database=parsed.path.lstrip("/"), charset="utf8mb4",
                                 connect_timeout=10, read_timeout=20, write_timeout=20,
                                 autocommit=False, init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            self._pool = ConnectionPool(self._connect, max_connections=max_connections,
                                        max_idle_seconds=max_idle_seconds, acquire_timeout=self._options["connect_timeout"])
        elif url.startswith("sqlite:///"):
            self.path = url[len("sqlite:///"):]
            if not self.path:
                raise ValueError("测试数据库路径不能为空")
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            else:
                self._memory = self._sqlite_connection()
        else:
            raise ValueError("请配置OceanBase/MySQL业务数据库；测试须显式指定sqlite路径")

    def _sqlite_connection(self):
        connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=20)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        if self.path != ":memory:":
            connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _connect(self):
        if self.mysql:
            import pymysql
            return pymysql.connect(**self._options, cursorclass=pymysql.cursors.DictCursor)
        return self._memory or self._sqlite_connection()

    @contextmanager
    def atomic(self):
        """Keep synchronous repository calls on one connection until the complete operation commits."""
        with self.transaction() as tx:
            previous=getattr(self._atomic,'tx',None)
            self._atomic.tx=tx
            try:
                yield tx
            finally:
                self._atomic.tx=previous

    @contextmanager
    def transaction(self, *, write: bool = True, snapshot: bool = False):
        """snapshot=True gives a read-only repeatable view for multi-statement projections."""
        active=getattr(self._atomic,'tx',None)
        if active is not None:
            # Preserve each existing repository transaction's rollback boundary inside a larger operation.
            depth=getattr(self._atomic,'depth',0)
            name='xj_inner_'+str(depth)
            active.execute('SAVEPOINT '+name)
            self._atomic.depth=depth+1
            before=active.changed_rows
            try:
                yield active
            except BaseException:
                active.execute('ROLLBACK TO SAVEPOINT '+name)
                active.changed_rows=before
                raise
            finally:
                self._atomic.depth=depth
                active.execute('RELEASE SAVEPOINT '+name)
            return
        if self.mysql:
            connection = self._pool.acquire()
            healthy = False
            try:
                if snapshot:
                    with closing(connection.cursor()) as cursor:
                        # Next transaction only; the session keeps READ COMMITTED.
                        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        cursor.execute("START TRANSACTION READ ONLY")
                else:
                    connection.begin()
                yield Transaction(connection, True)
                connection.commit()
                healthy = True
            except BaseException:
                try:
                    connection.rollback()
                except Exception:
                    pass
                raise
            finally:
                self._pool.release(connection, healthy=healthy)
            return
        # Only the explicit in-memory test database shares a connection.
        lock = self._lock if self._memory else nullcontext()
        with lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield Transaction(connection, False)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                if connection is not self._memory:
                    connection.close()

    def initialize(self, statements: list[str]):
        with self.transaction() as tx:
            for statement in statements:
                tx.execute(statement)


@contextmanager
def sqlite_rows(path, *, timeout, uri=False, full_sync=False):
    """本地业务日志的一次事务：返回具名列，提交或回滚后关闭专用连接。"""
    with closing(sqlite3.connect(path, timeout=timeout, uri=uri)) as db:
        db.row_factory = sqlite3.Row
        if full_sync:
            db.execute('PRAGMA synchronous=FULL')
        with db:
            yield db


# Export uses a server-side cursor for MySQL; a bounded fetchmany loop for SQLite.
def stream_rows(database,sql,parameters=(),batch_size=500):
    if not 1<=batch_size<=2000:raise ValueError('读取批量无效')
    with database.transaction(write=False) as tx:
        if database.mysql:
            import pymysql
            cursor=tx.connection.cursor(pymysql.cursors.SSDictCursor)
            cursor.execute(sql.replace('?', '%s'),parameters)
        else:cursor=tx.execute(sql,parameters)
        with closing(cursor):
            while rows := cursor.fetchmany(batch_size):
                yield from map(dict, rows)
