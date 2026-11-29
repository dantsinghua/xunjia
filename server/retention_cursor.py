"""有界扫描目录和附件日志；游标只由持有当前事务的调用方推进。"""


def scan_window(db, cursor, high_water_sql, page_sql, limit):
    position, ceiling = cursor if cursor is not None else (0, None)
    while True:
        if ceiling is None or position >= ceiling:
            position = 0
            ceiling = db.execute(high_water_sql).fetchone()[0]
        rows = db.execute(page_sql, (position, ceiling, limit)).fetchall()
        if rows or not position:
            return rows, ceiling
        # 尾段被清理或不再满足条件时，从当前高水位重扫一次。
        position, ceiling = 0, None


def ensure_singleton_cursor(db, table):
    # 表名和查询均来自程序内的固定日志定义。
    db.execute(f"CREATE TABLE IF NOT EXISTS {table}(singleton INTEGER PRIMARY KEY,position INTEGER,ceiling INTEGER)")
    if 'ceiling' not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
        db.execute(f"ALTER TABLE {table} ADD COLUMN ceiling INTEGER")


def singleton_page(db, table, high_water_sql, page_sql, limit):
    cursor = db.execute(f"SELECT position,ceiling FROM {table} WHERE singleton=1").fetchone()
    rows, ceiling = scan_window(db, cursor, high_water_sql, page_sql, limit)
    if rows:
        db.execute(f"INSERT INTO {table} VALUES(1,?,?) ON CONFLICT(singleton) DO UPDATE SET position=excluded.position,ceiling=excluded.ceiling",
                   (rows[-1][0], ceiling))
    return rows
