"""行情订阅组归属与指定清算口径的公开报价投影。"""
from __future__ import annotations

import json

from .market_filters import CHIPS, CLEARINGS, TENOR_YEARS, group_clearings


# ---------------------------------------------------------------- 订阅组(契约 §3)
# 剩余期限桶,按 residual_days 半开区间划分;SQL 谓词与 Python 端必须用同一张表,
# 否则 REST 翻页和 WS 推送对同一只券会给出不同的组归属。
TENOR_BUCKETS: dict[str, tuple[int | None, int | None]] = {
    name: (365 * lo if lo else None, 365 * hi if hi is not None else None)
    for name, (lo, hi) in TENOR_YEARS.items()
}


def tenor_bucket(days: int | None) -> str:
    d = days or 0
    for name, (lo, hi) in TENOR_BUCKETS.items():
        if (lo is None or d >= lo) and (hi is None or d < hi):
            return name
    return "gt10"


_CLEARING_GROUP_NAMES = {value: "bond-clearing_" + key for key, value in CLEARINGS.items()}


def clearing_group(clearing: str | None) -> str:
    """清算沿用展示口径 '+0/+1/+N',组名按契约用 T0/T1/TN。"""
    return _CLEARING_GROUP_NAMES.get(clearing, "bond-clearing_UNKNOWN")


BID_FIELDS = ('ob', 'obv', 'obs')
OFFER_FIELDS = ('oo', 'oov', 'oos')
PUBLIC_QUOTE_FIELDS = dict(zip(
    ('best_bid', 'best_bid_vol', 'best_bid_side', 'best_ofr', 'best_ofr_vol', 'best_ofr_side', 'firmness', 'clearing'),
    (*BID_FIELDS, *OFFER_FIELDS, 'firmness', 'clearing'),
))
SETTLEMENT_FIELDS = (*PUBLIC_QUOTE_FIELDS, 'issue_time')


def settlement_quotes(raw):
    """Bounded public-only projection; nested private fields are never forwarded."""
    try:
        rows = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return {}
    if not isinstance(rows, dict) or len(rows) > 32:
        return {}
    return {key: {field: value.get(field) if value.get(field) is None or isinstance(value.get(field), (str, int, float)) else None
                  for field in SETTLEMENT_FIELDS}
            for key, value in rows.items() if isinstance(key, str) and isinstance(value, dict)
            and key == (value.get('clearing') or 'unknown')}


def requested_clearings(f):
    """None means unrestricted; an empty list means contradictory filters."""
    chip = f['chips'].get('清算', 0)
    groups = group_clearings(f['groups'])
    if chip:
        clear = CHIPS['清算'][chip]
        return [clear] if not groups or clear in groups else []
    return list(dict.fromkeys(c for c in groups if c is not None)) if groups else None


def project_settlement(row, wanted, *, api=False):
    """Select one public settlement without changing bond identity or private data."""
    if wanted is None:
        return dict(row)
    variants = settlement_quotes(row.get('settlement_quotes'))
    current = row.get('clearing')
    chosen = current if current in wanted else next((c for c in wanted if c in variants), None)
    if not variants and current in wanted:
        return dict(row)
    selected = variants.get(chosen or 'unknown', {}) if chosen in wanted else {}
    result = dict(row)
    # 切换清算档只覆盖该档价格、数量及来源，保留原报价的 issue_time。
    for column, api_field in PUBLIC_QUOTE_FIELDS.items():
        result[api_field if api else column] = selected.get(column)
    return result


def static_groups(s: dict) -> frozenset[str]:
    """一只券由静态属性决定的组:all / 券种 / 评级 / 期限 / 区域。
    种子里有契约枚举之外的值(券种"其他"、评级"无评级"/"A"、区域"其他"),
    不做丢弃而是原样落成 bond-xxx_其他,让前端能订到全部数据;枚举差异见交付报告。"""
    return frozenset({
        "bond-all",
        f"bond-type_{s.get('bond_type') or '其他'}",
        f"bond-rating_{s.get('bond_rating') or '无评级'}",
        f"bond-tenor_{tenor_bucket(s.get('residual_days'))}",
        f"bond-prov_{s.get('prov') or '其他'}",
    })


def groups_of(static_row: dict, clearing: str | None) -> frozenset[str]:
    """一条流水所属的全部组 = 券的静态组 ∪ 该笔报价的清算组。

    取舍(多组归属):契约 §1 里 quote_flow.group_name 是单值列,而一只券天然同时属于
    六个维度的组。这里**不**建 6 倍行数的成员表,而是:
      - group_name 只存"主组" = 清算组 bond-clearing_*。选它是因为六个维度里只有清算
        由报价本身决定,其余五个都是券的静态属性,匹配时 join bond_static 即可推出;
      - 网关 / REST 按订阅匹配时用本函数(或 server/market_filter_sql.py 中的 SQL 等价物)算全集。
    代价:idx_latest_group 只对清算维度有索引价值,静态维度走 bond_static 自己的索引;
    在 400 只券的量级下无感,生产若要按组高频扫表再换成员表,协议不受影响。
    """
    return static_groups(static_row) | {clearing_group(clearing)}
