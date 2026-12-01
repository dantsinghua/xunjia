"""SQLite 行情读取的筛选谓词，按调用方原有顺序返回 SQL 与绑定参数。"""
from __future__ import annotations

import json

from .domain import decimal
from .market_filters import (
    CHIPS, CHIP_FIELDS, CHIP_TENOR_YEARS, CLEARINGS, GROUP_FIELDS, PRICE_COLUMNS, PRICE_EPSILON, PRICE_FIELDS, TENOR_YEARS,
    price_bounds, tag_aliases,
)


# 两条查询共用公开券的身份要求，避免分页与订阅展示的券集合漂移。
NAMED_BOND_SQL = ("TRIM(IFNULL(s.sec_name,'')) != '' AND s.sec_name NOT LIKE '未入字典%'"
                  " AND TRIM(IFNULL(s.windcode,'')) != '' AND s.windcode NOT IN ('—', '-')"
                  " AND s.windcode NOT LIKE 'UNI%'")


_NUMERIC_COLUMNS = {field: f'xj_number({column})' for field, column in PRICE_COLUMNS.items()}
_PRICE_SQL = {name: _NUMERIC_COLUMNS[first] if second is None else f'({_NUMERIC_COLUMNS[first]}-{_NUMERIC_COLUMNS[second]})*100'
              for name, (first, second) in PRICE_FIELDS.items()}


def _year_clause(bounds):
    # 完整筛选允许文本期限回退。
    years = 'xj_years(s.residual_days,s.residual_maturity)'
    lo, hi = bounds
    if hi is None:
        return years + ' >= ?', [lo]
    return '(' + years + ' >= ? AND ' + years + ' < ?)', [lo, hi]


def _group_clause(group):
    dim, _, value = group.partition('_')
    if dim in GROUP_FIELDS:
        _, field = GROUP_FIELDS[dim]
        return field + ' = ?', [value]
    if dim == 'bond-clearing':
        clear = CLEARINGS.get(value)
        return ('l.clearing = ?', [clear]) if clear is not None else ('0', [])
    if dim == 'bond-tenor' and value in TENOR_YEARS:
        return _year_clause(TENOR_YEARS[value])
    return '0', []


def _join_clauses(clauses, operator):
    return operator.join(sql for sql, _ in clauses), [v for _, values in clauses for v in values]


def _group_filters(groups):
    """同一维度内取 OR，跨维度取 AND；`bond-all` 恒真，未知组不匹配任何券。"""
    dimensions = {}
    for group in groups:
        if group == 'bond-all':
            continue  # 恒真,不必进 WHERE
        dimensions.setdefault(group.partition('_')[0], []).append(_group_clause(group))
    parts = []
    for clauses in dimensions.values():
        sql, params = _join_clauses(clauses, ' OR ')
        parts.append(('(' + sql + ')', params))
    return parts


def _has_tag(raw, name, tag):
    try:
        tags = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        tags = []
    return tag in str(name or '') or isinstance(tags, list) and all(isinstance(value, str) for value in tags) and tag in tags


def _filter_where(f: dict, statuses: dict) -> tuple[str, list]:
    """Compile the full public FilterSpec; values never become SQL identifiers.

    The small scalar functions registered on the cache connection preserve the
    Python contract for Unicode case folding, finite numbers and textual tenors.
    Filtering happens before LIMIT, without hydrating public rows in Python.
    """
    clauses = [(NAMED_BOND_SQL, [])]
    keyword = f['keyword'].strip().lower()
    if keyword:
        clauses.append(("(instr(xj_lower(s.windcode),?) > 0 OR instr(xj_lower(s.sec_name),?) > 0 OR instr(xj_lower(s.issuer),?) > 0)", [keyword] * 3))
    for name, _, field in CHIP_FIELDS:
        index = f['chips'].get(name, 0)
        if field and index:
            clauses.append((field + ' = ?', [CHIPS[name][index]]))
    # Scheme is not supplied by the public quote source, just as in projection.
    if f['chips'].get('方案', 0):
        clauses.append(('0', []))
    index = f['chips'].get('当前状态', 0)
    if index:
        label = CHIPS['当前状态'][index]
        if label == '待询价':
            operator = 'NOT IN'
            codes = [code for code, status in statuses.items() if status != label]
        else:
            operator = 'IN'
            codes = [code for code, status in statuses.items() if status == label]
        clauses.append((f's.windcode {operator} (SELECT value FROM json_each(?))', [json.dumps(codes)]))
    index = f['chips'].get('标签', 0)
    if index:
        tag = CHIPS['标签'][index]
        aliases = tag_aliases(tag)
        sql = ' OR '.join('xj_has_tag(s.tags,s.sec_name,?)' for _ in aliases)
        clauses.append(('(' + sql + ')', aliases))
    index = f['chips'].get('期限', 0)
    if index:
        clauses.append(_year_clause(CHIP_TENOR_YEARS[index]))
    clauses.extend(_group_filters(f['groups']))
    for key, operator, raw, epsilon in price_bounds(f['prices']):
        clauses.append(('(' + _PRICE_SQL[key] + ') ' + operator + ' ?', [float(decimal(raw)) + epsilon]))
    return _join_clauses(clauses, ' AND ')
