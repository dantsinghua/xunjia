"""认证详情 HTTP 返回历史点、今日总数；账户指令只来自本人投影。"""
import pytest

from tests.acceptance.test_market_http_ws import headers, market_http


@pytest.mark.parametrize("today", [0, 87])
def test_market_detail_preserves_series_as_of_and_total(market_http, today):
    app, client, tokens, rows, _ = market_http
    code = rows[0]["code"]
    as_of = 1795742400
    hist = {"as_of": as_of, "avg_trade": [{"t": as_of-86400, "y": 1.58}],
            "cnbd_val": [{"t": as_of-86400, "y": 1.61}]}
    trades = [{"time": as_of-i, "yield": 1.6} for i in range(min(50, today))]
    app.state.market.detail_provider = lambda _: {
        "hist": hist, "trades_total_today": today, "trades": trades,
        "instructions": [{"group_id": "foreign"}],
    }
    response = client.get(f"/api/bond/{code}", headers=headers(tokens["a"]))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["hist"] == hist
    assert data["trades"] == trades
    assert data["trades_total_today"] == today
    assert data["instructions"] == []


@pytest.mark.parametrize("today", [0, 87])
def test_qb_detail_reads_daily_average_and_uncapped_count(monkeypatch, today):
    """用本地临时关系表执行行情源的 SELECT，以两笔成交独立计算昨日均值。"""
    from contextlib import contextmanager
    from datetime import date, datetime, timedelta
    import sqlite3
    from server.qb_source import QBSource

    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = midnight - timedelta(hours=12)
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE qb_live_trade(id INTEGER PRIMARY KEY, bond_uni_code INTEGER, trade_time TEXT,
            broker_id INTEGER, deal_type INTEGER, trade_yield REAL, cnbd_yield REAL, capture_time TEXT);
        CREATE TABLE qb_live_best_quote(id INTEGER PRIMARY KEY, bond_uni_code INTEGER, update_time TEXT,
            bid_yield REAL, ofr_yield REAL, cnbd_yield_mat REAL, bid_quote_type INTEGER, ofr_quote_type INTEGER,
            bid_vol_str TEXT, ofr_vol_str TEXT, cnbd_date TEXT, capture_time TEXT);
    """)
    events = [(1, yesterday, 1.56), (1, yesterday + timedelta(seconds=1), 1.60),
              (2, yesterday, 9.99), (1, yesterday - timedelta(days=250), 8.88)]
    events += [(1, midnight + timedelta(microseconds=i), 2.0) for i in range(today)]
    db.executemany("INSERT INTO qb_live_trade(bond_uni_code,trade_time,trade_yield,broker_id,deal_type) "
                   "VALUES(?,?,?,1,1)", [(u, t.isoformat(" "), y) for u, t, y in events])

    db.executemany("INSERT INTO qb_live_best_quote(bond_uni_code,update_time,cnbd_date,cnbd_yield_mat) "
                   "VALUES(?,?,?,?)", [
                       (1, str(yesterday), str(yesterday.date()), 1.61),
                       (1, str(yesterday + timedelta(seconds=1)), str(yesterday.date()), 1.62),
                       (2, str(yesterday), str(yesterday.date()), 9.99),
                   ])

    class Connection:
        @contextmanager
        def cursor(self):
            cur = db.cursor()

            class Cursor:
                def execute(self, sql, args):
                    cur.execute(sql.replace("%s", "?"), tuple(str(x) if isinstance(x, date) else x for x in args))

                def fetchall(self):
                    return [tuple(datetime.fromisoformat(x) if isinstance(x, str) and len(x) > 10
                                  and x[4] == "-" and x[7] == "-" else x for x in row) for row in cur.fetchall()]

                def fetchone(self):
                    return cur.fetchone()

            try:
                yield Cursor()
            finally:
                cur.close()

    source = QBSource(connection_options={})
    source.book[1] = {}
    monkeypatch.setattr(source, "_c", Connection)
    try:
        result = source.detail("1")
    finally:
        db.close()
    assert result["trades_total_today"] == today
    assert len(result["trades"]) == min(today, 50)
    hist = result["hist"]
    assert midnight.timestamp() <= hist["as_of"] <= datetime.now().timestamp()
    assert all(isinstance(p["t"], (int, float)) for p in hist["avg_trade"])
    days = [(datetime.fromtimestamp(p["t"]).date(), p["y"]) for p in hist["avg_trade"]]
    assert days == [(yesterday.date(), pytest.approx(1.58))] + ([(midnight.date(), 2.0)] if today else [])
    assert hist["cnbd_val"] == [{"t": hist["avg_trade"][0]["t"], "y": pytest.approx(1.62)}]
