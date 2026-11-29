"""SQLite 行情读取的筛选谓词，按调用方原有顺序返回 SQL 与绑定参数。"""
from __future__ import annotations

import json
from typing import Iterable

from .domain import decimal
from .market_filters import (
    CHIPS, CHIP_FIELDS, CHIP_TENOR_YEARS, CLEARINGS, GROUP_FIELDS, PRICE_COLUMNS, PRICE_EPSILON, PRICE_FIELDS, TENOR_YEARS,
    price_bounds, tag_aliases,
)
from .market_groups import TENOR_BUCKETS


# 两条查询共用公开券的身份要求，避免分页与订阅展示的券集合漂移。
NAMED_BOND_SQL = ("TRIM(IFNULL(s.sec_name,'')) != '' AND s.sec_name NOT LIKE '未入字典%'"
                  " AND TRIM(IFNULL(s.windcode,'')) != '' AND s.windcode NOT IN ('—', '-')"
                  " AND s.windcode NOT LIKE 'UNI%'")


_NUMERIC_COLUMNS = {field: f'xj_number({column})' for field, column in PRICE_COLUMNS.items()}
_PRICE_SQL = {name: _NUMERIC_COLUMNS[first] if second is None else f'({_NUMERIC_COLUMNS[first]}-{_NUMERIC_COLUMNS[second]})*100'
              for name, (first, second) in PRICE_FIELDS.items()}


def _year_clause(bounds):
    # 完整筛选允许文本期限回退，订阅组谓词仍按原始剩余天数分桶。
    years = 'xj_years(s.residual_days,s.residual_maturity)'
    lo, hi = bounds
    if hi is None:
        return years + ' >= ?', [lo]
    return '(' + years + ' >= ? AND ' + years + ' < ?)', [lo, hi]


def _group_clause(group, *, subscription):
    dim, separator, value = group.partition('_')
    if subscription and not separator:
        return None
    if dim in GROUP_FIELDS:
        _, field = GROUP_FIELDS[dim]
        return field + ' = ?', [value]
    if dim == 'bond-clearing':
        clear = CLEARINGS.get(value)
        return ('l.clearing = ?', [clear]) if clear is not None else ('0', [])
    if dim == 'bond-tenor' and value in TENOR_YEARS:
        if not subscription:
            return _year_clause(TENOR_YEARS[value])
        lo, hi = TENOR_BUCKETS[value]
        bounds = [(op, n) for op, n in (('>=', lo), ('<', hi)) if n is not None]
        clause = ' AND '.join('COALESCE(s.residual_days,0) ' + op + ' ?' for op, _ in bounds)
        return '(' + clause + ')', [n for _, n in bounds]
    return None if subscription else ('0', [])


def _group_predicate(group: str) -> tuple[str, list] | None:
    """把一个组名翻成 SQL 谓词(l = quote_latest, s = bond_static)。未知组返回 None。"""
    if group == 'bond-all':
        return '1=1', []
    return _group_clause(group, subscription=True)


def _join_clauses(clauses, operator):
    return operator.join(sql for sql, _ in clauses), [v for _, values in clauses for v in values]


def _group_filters(groups, *, subscription):
    dimensions = {}
    all_bonds = False
    for group in groups:
        if group == 'bond-all':
            all_bonds = True
            continue  # 恒真,不必进 WHERE
        predicate = _group_clause(group, subscription=subscription)
        if predicate is not None:
            dim = group.partition('_')[0]
            dimensions.setdefault(dim, []).append(predicate)
    if subscription and not dimensions and not all_bonds:
        return [('0', [])]  # 全是未知组:什么都不匹配,而不是退化成全量
    parts = []
    for clauses in dimensions.values():
        sql, params = _join_clauses(clauses, ' OR ')
        parts.append(('(' + sql + ')', params))
    return parts


def _groups_where(groups: Iterable[str]) -> tuple[str, list]:
    """把组名集合翻成 SQL WHERE。

    语义:**同一维度内取 OR,跨维度取 AND**。
    例:{bond-type_中票, bond-type_短融, bond-tenor_1to3}
       → (券种=中票 OR 券种=短融) AND (剩余期限∈[1,3))

    为什么不是全并集:WS 订阅天然是并集(订了哪些组就收哪些组),但筛选 UI 要的是交集
    ——用户选「中票 + 1~3Y」期望的是"又是中票又是 1~3Y",不是"中票的 或 1~3Y 的"。
    两边语义不同是本来面目:订阅负责"把流收窄到超集",列表/前端再按完整谓词收紧。
    `bond-all` 是恒真,和任何维度 AND 都不改变结果。
    """
    clauses = _group_filters(groups, subscription=True)
    return _join_clauses(clauses, ' AND ') if clauses else ('1=1', [])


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
    clauses.extend(_group_filters(f['groups'], subscription=False))
    for key, operator, raw, epsilon in price_bounds(f['prices']):
        clauses.append(('(' + _PRICE_SQL[key] + ') ' + operator + ' ?', [float(decimal(raw)) + epsilon]))
    return _join_clauses(clauses, ' AND ')
