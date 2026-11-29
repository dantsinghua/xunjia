"""实时行情管线 · SQLite 落地层(契约 docs/09 §1 / §3)。

三张表:
  bond_static  静态主数据,只读,worker 端整表缓存
  quote_flow   报价流水,flow_id 自增 = 行版本号
  quote_latest 每券最新一条的物化视图,列表首屏/翻页走它

为什么用 SQLite 而不是继续全内存:契约要求 flow_id 是"全局单调、重启不回退"的行版本,
内存计数器一重启就归零,前端 last-write-wins 会被旧版本号骗过去;AUTOINCREMENT 天然满足。
生产替换成 MySQL 时表结构同构,本模块只需换驱动。

线程模型:FastAPI 同步路由跑在线程池,生产端跑在事件循环(经 to_thread 写库),
所以这里用单连接 + RLock 串行化,而不是每次开连接——量级(每秒几十条)远不到需要连接池。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from itertools import count
from typing import Iterable

from .market_filter_sql import NAMED_BOND_SQL, _filter_where, _group_predicate, _groups_where, _has_tag
from .market_filters import maturity_years, number
from .market_groups import (
    PUBLIC_QUOTE_FIELDS, SETTLEMENT_FIELDS, TENOR_BUCKETS, clearing_group, groups_of, project_settlement,
    requested_clearings, settlement_quotes, static_groups, tenor_bucket,
)

DB_PATH = os.environ.get("XUNJIA_QUOTE_CACHE", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "quotes.db"))

_QUOTE_COLUMN_SQL = """  best_bid REAL, best_bid_vol INTEGER, best_bid_side TEXT,
  best_ofr REAL, best_ofr_vol INTEGER, best_ofr_side TEXT,
  firmness TEXT, clearing TEXT, status TEXT,
  ib REAL, ibv INTEGER, io REAL, iov INTEGER, settlement_quotes TEXT"""

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS qb_source_checkpoint (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bond_static (
  bond_uni_code TEXT PRIMARY KEY,
  windcode TEXT NOT NULL,
  sec_name TEXT NOT NULL,
  bond_type TEXT, residual_maturity TEXT, residual_days INTEGER,
  coupon REAL, bond_rating TEXT, issuer_rating TEXT, implied_rating TEXT,
  issuer TEXT, nature TEXT, industry TEXT, prov TEXT,
  is_public INTEGER, is_guaranteed INTEGER, is_subordinated INTEGER,
  is_perpetual INTEGER, is_udic INTEGER, embedded_option TEXT,
  tags TEXT,
  val_yield REAL, net_price REAL, mod_dur REAL, val_date TEXT
);
CREATE INDEX IF NOT EXISTS idx_static_windcode ON bond_static(windcode);
CREATE INDEX IF NOT EXISTS idx_static_type   ON bond_static(bond_type);
CREATE INDEX IF NOT EXISTS idx_static_rating ON bond_static(bond_rating);
CREATE INDEX IF NOT EXISTS idx_static_prov   ON bond_static(prov);

CREATE TABLE IF NOT EXISTS quote_flow (
  flow_id INTEGER PRIMARY KEY AUTOINCREMENT,
  bond_uni_code TEXT NOT NULL,
  group_name TEXT NOT NULL,
  issue_time INTEGER NOT NULL,
{_QUOTE_COLUMN_SQL}
);
CREATE INDEX IF NOT EXISTS idx_flow_group ON quote_flow(group_name, flow_id DESC);
CREATE INDEX IF NOT EXISTS idx_flow_bond  ON quote_flow(bond_uni_code, flow_id DESC);

CREATE TABLE IF NOT EXISTS quote_latest (
  bond_uni_code TEXT PRIMARY KEY,
  flow_id INTEGER NOT NULL,
  group_name TEXT NOT NULL, issue_time INTEGER NOT NULL,
{_QUOTE_COLUMN_SQL}
);
CREATE INDEX IF NOT EXISTS idx_latest_page ON quote_latest(flow_id DESC,bond_uni_code DESC);
CREATE INDEX IF NOT EXISTS idx_latest_group ON quote_latest(group_name, flow_id DESC);
"""

_STATIC_FLAGS = ("is_public", "is_guaranteed", "is_subordinated", "is_perpetual", "is_udic")
STATIC_COLS = (
    "bond_uni_code", "windcode", "sec_name",
    "bond_type", "residual_maturity", "residual_days",
    "coupon", "bond_rating", "issuer_rating", "implied_rating",
    "issuer", "nature", "industry", "prov",
    *_STATIC_FLAGS, "embedded_option",
    "tags", "val_yield", "net_price", "mod_dur", "val_date",
)
# 推送只带这些(契约 §2.2 QuoteDelta 的可选字段),顺序与建表一致
DYN_COLS = (
    *PUBLIC_QUOTE_FIELDS, "status", "ib", "ibv", "io", "iov", "settlement_quotes",
)
FLOW_COLS = ("bond_uni_code", "group_name", "issue_time") + DYN_COLS

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()
_transactions = count()


@contextmanager
def transaction():
    """串行事务；嵌套使用保存点，让静态、流水和消费水位一起提交。"""
    with _lock:
        c = conn()
        nested = c.in_transaction
        marker = f"market_{next(_transactions)}"
        c.execute(f"SAVEPOINT {marker}" if nested else "BEGIN")
        try:
            yield c
            c.execute(f"RELEASE {marker}" if nested else "COMMIT")
        except BaseException:
            if c.in_transaction:
                if nested:
                    c.execute(f"ROLLBACK TO {marker}")
                    c.execute(f"RELEASE {marker}")
                else:
                    c.execute("ROLLBACK")
            raise


def _projected_latest(wanted):
    if wanted is None:
        return 'quote_latest l', []
    # SQL projects before filtering/count/LIMIT; no full-book Python hydration.
    fields = ','.join(("CASE WHEN q.settlement_quotes IS NOT NULL THEN json_extract(q.projected, '$."+col+"') ELSE q."+col+' END AS '+col)
                      if col in PUBLIC_QUOTE_FIELDS else 'q.'+col for col in _LATEST_COLS)
    return ('(SELECT '+fields+' FROM (SELECT *,xj_settlement(settlement_quotes,clearing,?) AS projected FROM quote_latest) q) l',
            [json.dumps(wanted)])


def _connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.create_function('xj_number', 1, number, deterministic=True)
    c.create_function('xj_years', 2, maturity_years, deterministic=True)
    c.create_function('xj_lower', 1, lambda value: str(value or '').lower(), deterministic=True)
    c.create_function('xj_has_tag', 3, _has_tag, deterministic=True)
    c.create_function('xj_settlement', 3, lambda raw, clear, wanted: json.dumps(
        project_settlement({'settlement_quotes': raw, 'clearing': clear}, json.loads(wanted))), deterministic=True)
    # WAL:生产端持续写、REST 并发读,不能让读把写卡住
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def conn() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("db 未初始化,先调 init_db()")
    return _conn


def init_db(static_rows: list[dict] | None = None, path: str = DB_PATH) -> sqlite3.Connection:
    """建表 + 灌静态主数据。幂等:表已有数据就跳过,重复调用不会重复灌。

    static_rows 每项按 STATIC_COLS 取值(tags 可给 list,这里转 JSON)。
    """
    global _conn
    with _lock:
        if _conn is None:
            _conn = _connect(path)
        c = _conn
        c.executescript(_SCHEMA)
        for table in ('quote_flow', 'quote_latest'):
            if 'settlement_quotes' not in {r['name'] for r in c.execute('PRAGMA table_info('+table+')')}:
                c.execute('ALTER TABLE '+table+' ADD COLUMN settlement_quotes TEXT')
        if static_rows:
            n = c.execute("SELECT COUNT(*) FROM bond_static").fetchone()[0]
            if n == 0:
                rows = []
                for s in static_rows:
                    r = dict(s)
                    if isinstance(r.get("tags"), (list, tuple)):
                        r["tags"] = json.dumps(r["tags"], ensure_ascii=False)
                    for k in _STATIC_FLAGS:
                        r[k] = None if r.get(k) is None else int(bool(r[k]))
                    rows.append(tuple(r.get(k) for k in STATIC_COLS))
                with transaction():
                    c.executemany(
                        f"INSERT INTO bond_static ({','.join(STATIC_COLS)}) VALUES ({','.join('?' * len(STATIC_COLS))})",
                        rows,
                    )
        return c


# ---------------------------------------------------------------- 写
_INSERT_FLOW = f"INSERT INTO quote_flow ({','.join(FLOW_COLS)}) VALUES ({','.join('?' * len(FLOW_COLS))})"
_LATEST_COLS = ("bond_uni_code", "flow_id", "group_name", "issue_time") + DYN_COLS
_UPSERT_LATEST = (
    f"INSERT INTO quote_latest ({','.join(_LATEST_COLS)}) VALUES ({','.join('?' * len(_LATEST_COLS))}) "
    "ON CONFLICT(bond_uni_code) DO UPDATE SET "
    + ", ".join(f"{k}=excluded.{k}" for k in _LATEST_COLS[1:])
    # 守卫:只允许版本号前进。生产端并发/重放时旧流水绝不能盖掉新的
    + " WHERE excluded.flow_id > quote_latest.flow_id"
)


def _write_one(c: sqlite3.Connection, delta: dict) -> int:
    cur = c.execute(_INSERT_FLOW, tuple(delta.get(k) for k in FLOW_COLS))
    fid = cur.lastrowid
    c.execute(_UPSERT_LATEST, (delta["bond_uni_code"], fid, delta["group_name"], delta["issue_time"])
              + tuple(delta.get(k) for k in DYN_COLS))
    return fid


def upsert_quote(delta: dict) -> int:
    """写一条流水 + 刷新 quote_latest,返回自增 flow_id。delta 键见 FLOW_COLS。"""
    with transaction() as c:
        fid = _write_one(c, delta)
    return fid


def upsert_quotes(deltas: list[dict]) -> list[int]:
    """批量版:一个事务写一整批,生产端每个 tick 只进一次锁。"""
    if not deltas:
        return []
    with transaction() as c:
        ids = [_write_one(c, d) for d in deltas]
    return ids


# ---------------------------------------------------------------- 读
def _static_dict(row: sqlite3.Row) -> dict:
    d = {k: row[k] for k in STATIC_COLS}
    try:
        d["tags"] = json.loads(d["tags"]) if d["tags"] else []
    except Exception:
        d["tags"] = []
    for k in _STATIC_FLAGS:
        d[k] = None if d[k] is None else bool(d[k])
    return d


def static_all() -> list[dict]:
    with _lock:
        rows = conn().execute(f"SELECT {','.join(STATIC_COLS)} FROM bond_static ORDER BY bond_uni_code").fetchall()
    return [_static_dict(r) for r in rows]


def static_by_codes(codes: Iterable[str]) -> list[dict]:
    codes = [c for c in codes if c]
    if not codes:
        return []
    out = []
    with _lock:
        # SQLite 单条语句绑定参数上限 999(旧版),分片查
        for i in range(0, len(codes), 500):
            chunk = codes[i:i + 500]
            rows = conn().execute(
                f"SELECT {','.join(STATIC_COLS)} FROM bond_static WHERE bond_uni_code IN ({','.join('?' * len(chunk))})",
                chunk,
            ).fetchall()
            out.extend(_static_dict(r) for r in rows)
    return out


def drop_unnamed() -> int:
    """删掉没有真实简称的占位券。列表不再出现「未入字典」和 UNI 代码。"""
    with transaction() as c:
        ids = [r[0] for r in c.execute(
            'SELECT s.bond_uni_code FROM bond_static s WHERE NOT (' + NAMED_BOND_SQL + ')'
        ).fetchall()]
        if not ids:
            return 0
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for table in ('quote_latest', 'quote_flow', 'bond_static'):
                c.execute(f"DELETE FROM {table} WHERE bond_uni_code IN ({marks})", chunk)
        return len(ids)


def latest_by_groups(groups: Iterable[str], before: int = 0, limit: int = 0) -> tuple[list[dict], int]:
    """quote_latest ⋈ bond_static,按 flow_id 倒序做 keyset 翻页。

    返回 (rows, total):rows 每项 = {"latest": {...}, "static": {...}};
    before>0 只取 flow_id < before;limit=0 表示不限。total 是命中组的券数(≤ 券总数)。
    """
    groups = list(groups) or ["bond-all"]
    where, params = _groups_where(groups)
    latest, projection_params = _projected_latest(requested_clearings({'chips': {}, 'groups': groups}))
    params = projection_params + params
    sql_from = (' FROM ' + latest + ' JOIN bond_static s ON s.bond_uni_code=l.bond_uni_code'
                + ' WHERE ' + where + ' AND ' + NAMED_BOND_SQL)
    # 订阅列表沿用进程锁，公开/私有分页则由调用方在一个数据库快照内读取。
    with _lock:
        rows, total = _quote_page(conn(), sql_from, params, _LATEST_COLS, ('l.flow_id',),
                                  before=before, limit=limit)
    result = _quote_rows(rows, _LATEST_COLS)
    for row in result:
        latest = row['latest']
        latest['group_name'] = clearing_group(latest['clearing'])
    return result, total


def counts() -> dict:
    """自测 / dev 用:各表行数与 flow_id 高水位。"""
    with _lock:
        c = conn()
        result = {table: c.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                  for table in ('bond_static', 'quote_flow', 'quote_latest')}
        result['max_flow_id'] = c.execute('SELECT COALESCE(MAX(flow_id),0) FROM quote_flow').fetchone()[0]
        return result


# Public-query path. Private cache columns are deliberately absent here.
_PUBLIC_LATEST_COLS = ('bond_uni_code', 'flow_id', 'issue_time', *PUBLIC_QUOTE_FIELDS, 'settlement_quotes')


def _quote_rows(rows, latest_columns):
    return [{'latest': {col: row[col] for col in latest_columns}, 'static': _static_dict(row)}
            for row in rows]


def _quote_page(db, sql_from, params, latest_columns, cursor_columns, *, before, before_uni=0, limit):
    # COUNT 先于游标。公开和订阅查询从 latest 取券标识，私有静态行从 static 取。
    total = db.execute('SELECT COUNT(*)' + sql_from, params).fetchone()[0]
    static_columns = STATIC_COLS[1:] if latest_columns else STATIC_COLS
    columns = ['l.' + col for col in latest_columns] + ['s.' + col for col in static_columns]
    sql = 'SELECT ' + ','.join(columns) + sql_from
    page_params = list(params)
    if before:
        if before_uni:
            sql += ' AND (' + ','.join(cursor_columns) + ') < (?,?)'
            page_params.extend([before, str(before_uni)])
        else:
            sql += ' AND ' + cursor_columns[0] + ' < ?'
            page_params.append(before)
    # 私有静态行的 flow_id 恒为 -1，只在游标比较中使用，排序仍走券标识。
    sql += ' ORDER BY ' + ','.join(col + ' DESC' for col in cursor_columns if col != '-1')
    if limit:
        sql += ' LIMIT ?'
        page_params.append(limit)
    return db.execute(sql, page_params).fetchall(), total


def query_public(f: dict, statuses: dict, *, before=0, before_uni=0, limit=50,
                 codes=None, excluded=(), private_codes=()) -> tuple[list[dict], int]:
    """Count and bounded keyset query in one cache snapshot (never OFFSET)."""
    if type(limit) is not int or not 1 <= limit <= 100001:
        raise ValueError('行情读取上限无效')
    where, params = _filter_where(f, statuses)
    if codes is not None:
        if not codes:
            return [], 0
        if len(codes) > 500:
            raise ValueError('券列表超过500条')
        where += ' AND s.windcode IN (' + ','.join('?' for _ in codes) + ')'
        params.extend(codes)
    if excluded:
        where += ' AND s.windcode NOT IN (SELECT value FROM json_each(?))'
        params.append(json.dumps(list(excluded)))
    where += ' AND (xj_number(l.best_bid) IS NOT NULL OR xj_number(l.best_ofr) IS NOT NULL OR s.windcode IN (SELECT value FROM json_each(?)))'
    params.append(json.dumps(list(private_codes)))
    latest, projection_params = _projected_latest(requested_clearings(f))
    params = projection_params + params
    sql_from = ' FROM '+latest+' JOIN bond_static s ON s.bond_uni_code=l.bond_uni_code WHERE ' + where
    with transaction() as db:
        rows, total = _quote_page(db, sql_from, params, _PUBLIC_LATEST_COLS, ('l.flow_id', 'l.bond_uni_code'),
                                  before=before, before_uni=before_uni, limit=limit)
    return _quote_rows(rows, _PUBLIC_LATEST_COLS), total


def query_private_static(f: dict, statuses: dict, *, windcodes, before=0, before_uni=0,
                         limit=50, codes=None, excluded=(), exclude_public=False):
    """Request-local static carriers, indexed by Wind code, never cached as quotes."""
    if type(limit) is not int or not 1<=limit<=100001:raise ValueError('行情读取上限无效')
    wanted=set(windcodes)
    if len(wanted)>100000:raise ValueError('本人内部意向候选超过10万条，请缩小范围')
    wanted.difference_update(excluded)
    if codes is not None:
        if len(codes)>500:raise ValueError('券列表超过500条')
        wanted.intersection_update(codes)
    if not wanted:return [],0
    where,params=_filter_where(f,statuses)
    # The same filter compiler sees genuinely absent public economics. Neither
    # saved floors nor old shared-cache intent can become a public price.
    empty='(SELECT '+','.join('NULL AS '+col for col in _PUBLIC_LATEST_COLS[2:])+') l'
    where+=' AND s.windcode IN (SELECT value FROM json_each(?))'
    params.append(json.dumps(sorted(wanted)))
    # A non-unique dictionary alias still yields one deterministic real carrier.
    where+=" AND s.bond_uni_code=(SELECT MAX(candidate.bond_uni_code) FROM bond_static candidate WHERE candidate.windcode=s.windcode AND TRIM(IFNULL(candidate.sec_name,''))!='' AND candidate.sec_name NOT LIKE '未入字典%')"
    if exclude_public:
        # Membership is tested before quote filters/cursor/LIMIT, across the
        # whole channel. A filtered-out public row must not reappear as private.
        where+=' AND NOT EXISTS (SELECT 1 FROM bond_static member JOIN quote_latest q ON q.bond_uni_code=member.bond_uni_code WHERE member.windcode=s.windcode)'
    sql_from=' FROM bond_static s CROSS JOIN '+empty+' WHERE '+where
    with transaction() as db:
        rows, total = _quote_page(db, sql_from, params, (), ('-1', 's.bond_uni_code'),
                                  before=before, before_uni=before_uni, limit=limit)
    return [{'latest':{'bond_uni_code':row['bond_uni_code'],'flow_id':-1,'issue_time':None},
             'static':_static_dict(row)} for row in rows],total
