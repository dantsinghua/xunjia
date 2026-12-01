"""Legacy group-subscription reader of quote_latest, retired from production and kept for tests."""
from server import market_cache as db
from server.market_filter_sql import NAMED_BOND_SQL
from tests.market_filter_support import groups_where


def latest_by_groups(groups, before=0, limit=0):
    """quote_latest ⋈ bond_static, keyset by flow_id DESC; returns (rows, total)."""
    groups = list(groups) or ["bond-all"]
    where, params = groups_where(groups)
    latest, projection_params = db._projected_latest(db.requested_clearings({'chips': {}, 'groups': groups}))
    params = projection_params + params
    sql_from = (' FROM ' + latest + ' JOIN bond_static s ON s.bond_uni_code=l.bond_uni_code'
                + ' WHERE ' + where + ' AND ' + NAMED_BOND_SQL)
    with db.snapshot() as connection:
        rows, total = db._quote_page(connection, sql_from, params, db._LATEST_COLS, ('l.flow_id',),
                                     before=before, limit=limit)
    result = db._quote_rows(rows, db._LATEST_COLS)
    for row in result:
        row['latest']['group_name'] = db.clearing_group(row['latest']['clearing'])
    return result, total
