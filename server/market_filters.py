"""行情列表的筛选合同及内存行匹配，供公开行情、私有 QT 和导出共用。"""
from __future__ import annotations

import math
import re

from .domain import decimal


CHIPS = {
    '当前状态':['全部','待询价','询价中','待回执','发送失败','转人工','已报价','还价中','待人工确认','已成交','已暂停','未成交','已撤价','已放弃','待核对','停止中'],
    '方案':['默认方案','Z1','D1','D3','习情','我的关注'],
    '报价类型':['全部','实盘','可部分执行','意向价'],
    '清算':['全部','+0','+1','+N'], '标签':['全部','绿色债','科创债','公募','私募'],
    '类型':['全部信用','国债','政金债','中票','短融','PPN','公司债','企业债','ABS','次级债'],
    '期限':['不限','<1Y','1–3Y','3–5Y','5–7Y','7–10Y','10Y+'],
}
# 单字段使用原单位；双字段按首项减次项的收益率差换算为 BP。
PRICE_COLUMNS = {'ob': 'l.best_bid', 'oo': 'l.best_ofr', 'val_yield': 's.val_yield',
                 'obv': 'l.best_bid_vol', 'oov': 'l.best_ofr_vol'}
PRICE_FIELDS = {'Bid': ('ob', None), 'Ofr': ('oo', None), 'Bid-中债': ('ob', 'val_yield'),
                '中债-Ofr': ('val_yield', 'oo'), '买量': ('obv', None), '卖量': ('oov', None)}
PRICES = tuple(PRICE_FIELDS)

# 组名顺序对应 UI 期限选项 1..6。筛选按年取左闭右开区间，末档没有上限。
TENOR_YEARS = {
    'lt1': (0, 1), '1to3': (1, 3), '3to5': (3, 5),
    '5to7': (5, 7), '7to10': (7, 10), 'gt10': (10, None),
}
CHIP_TENOR_YEARS = ((0, None), *TENOR_YEARS.values())
CLEARINGS = {'T0': '+0', 'T1': '+1', 'TN': '+N'}
# 行展示字段和 SQL 列成对列出。owner 状态与方案只在完整行上有值。
CHIP_FIELDS = (('当前状态', 'status', None), ('方案', 'scheme', None),
               ('报价类型', 'firmness', 'l.firmness'), ('清算', 'clearing', 'l.clearing'),
               ('类型', 'bondType', 's.bond_type'))
GROUP_FIELDS = {'bond-type': ('bondType', 's.bond_type'), 'bond-rating': ('bondRating', 's.bond_rating'),
                'bond-prov': ('prov', 's.prov')}
PRICE_EPSILON = 1e-9
_TAG_ALIASES = {'绿色债': ('绿色债', '绿'), '科创债': ('科创债', '科创')}


def price_bounds(prices):
    for key, bounds in prices.items():
        for part, operator, epsilon in (('lo', '>=', -PRICE_EPSILON), ('hi', '<=', PRICE_EPSILON)):
            raw = bounds.get(part)
            if raw not in (None, ''):
                yield key, operator, raw, epsilon


def tag_aliases(label):
    return _TAG_ALIASES.get(label, (label,))


def group_clearings(groups):
    # 未识别的清算组保留 None，使调用方能区分没有筛选与显式选了无效组。
    return [CLEARINGS.get(group.partition('_')[2]) for group in groups
            if group.startswith('bond-clearing_')]


def validate_filter(value):
    if not isinstance(value, dict):
        raise ValueError('筛选条件无效')
    if set(value) - {'keyword', 'chips', 'prices', 'channel', 'broker', 'groups'}:
        raise ValueError('不支持的筛选字段')
    result = {'keyword': '', 'chips': {}, 'prices': {}, 'channel': 'best', 'broker': '',
              'groups': ['bond-all'], **value}
    if not isinstance(result['keyword'], str) or len(result['keyword']) > 200:
        raise ValueError('关键词无效')
    if result['channel'] not in ('best', 'qt', 'broker', 'mm'):
        raise ValueError('报价通道无效')
    if not isinstance(result['broker'], str) or len(result['broker']) > 80:
        raise ValueError('经纪商无效')
    for field in ('chips', 'prices'):
        if not isinstance(result[field], dict):
            raise ValueError('筛选条件无效')
    for name, index in result['chips'].items():
        if name not in CHIPS or type(index) is not int or not 0 <= index < len(CHIPS[name]):
            raise ValueError('筛选选项无效')
    for name, bounds in result['prices'].items():
        if name not in PRICES or not isinstance(bounds, dict) or set(bounds) - {'lo', 'hi'}:
            raise ValueError('价格区间无效')
        lo, hi = [decimal(bounds[k]) if bounds.get(k) not in (None, '') else None for k in ('lo', 'hi')]
        if lo is not None and hi is not None and lo > hi:
            raise ValueError('区间下限大于上限')
    groups = result['groups']
    if not isinstance(groups, list) or len(groups) > 50 or any(not isinstance(g, str) or len(g) > 80 for g in groups):
        raise ValueError('订阅组无效')
    return result


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def maturity_years(days, term):
    value = number(days)
    if value is not None:
        return value / 365
    match = re.search(r'(\d+(?:\.\d+)?)\s*Y', str(term or ''), re.I)
    return number(match.group(1)) if match else None


def _in_tenor(years, bounds):
    lo, hi = bounds
    return years is not None and lo <= years and (hi is None or years < hi)


def _matches_groups(row, groups, years):
    dimensions = {}
    for group in groups:
        if group == 'bond-all':
            continue
        dim, _, value = group.partition('_')
        if dim in GROUP_FIELDS:
            field, _ = GROUP_FIELDS[dim]
            accepted = row.get(field) == value
        elif dim == 'bond-clearing':
            accepted = value in CLEARINGS and row.get('clearing') == CLEARINGS[value]
        elif dim == 'bond-tenor' and value in TENOR_YEARS:
            accepted = _in_tenor(years, TENOR_YEARS[value])
        else:
            accepted = False
        dimensions[dim] = dimensions.get(dim, False) or accepted
    return all(dimensions.values())


def matches(row, f):
    keyword = f['keyword'].strip().lower()
    if keyword and not any(keyword in str(row.get(k) or '').lower() for k in ('code', 'name', 'issuer')):
        return False
    chips = f['chips']
    for name, field, _ in CHIP_FIELDS:
        index = chips.get(name, 0)
        if index and row.get(field) != CHIPS[name][index]:
            return False
    tags = row.get('tags') or []
    if not isinstance(tags, list):
        tags = []
    if chips.get('标签', 0):
        aliases = tag_aliases(CHIPS['标签'][chips['标签']])
        if not any(tag in tags or tag in str(row.get('name') or '') for tag in aliases):
            return False
    years = maturity_years(row.get('residual_days'), row.get('term'))
    if chips.get('期限', 0) and not _in_tenor(years, CHIP_TENOR_YEARS[chips['期限']]):
        return False
    if not _matches_groups(row, f['groups'], years):
        return False
    numbers = {field: number(row.get(field)) for field in PRICE_COLUMNS}
    for key, operator, raw, epsilon in price_bounds(f['prices']):
        bound = float(decimal(raw)) + epsilon
        first, second = PRICE_FIELDS[key]
        value = numbers[first]
        if second is not None:
            other = numbers[second]
            value = (value - other) * 100 if value is not None and other is not None else None
        if value is None or (operator == '>=' and value < bound) or (operator == '<=' and value > bound):
            return False
    return True
