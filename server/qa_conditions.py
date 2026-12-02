"""Filters stated in the user's market question, independent of model keywords."""
from dataclasses import dataclass
import re
import unicodedata

from .market_filters import CHIPS
from .quote_channel import BROKERS
from .qa_quote_selection import CLEARING

NUMBER = r'\d+(?:\.\d+)?'
TENOR = re.compile(rf'(?<![\d.])({NUMBER})\s*(?:年|y)?\s*[-–—~～至到]\s*({NUMBER})\s*(?:年|y)(?![a-z])', re.I)
DIRECTIONS = {
    'bid': re.compile(r'(?<![a-z])bid(?![a-z])|买(?:入方向|方向|盘|方|价)', re.I),
    'ofr': re.compile(r'(?<![a-z])(?:ofr|offer)(?![a-z])|卖(?:出方向|方向|盘|方|价)', re.I),
}
TYPE_NAMES = {v: v for v in CHIPS['类型'][1:]}
TYPE_NAMES.update({'中期票据': '中票', 'MTN': '中票', '短期融资券': '短融', '政策性金融债': '政金债', '资产支持证券': 'ABS',
                   '存单': '存单', '同业存单': '存单', 'NCD': '存单', '地方债': '地方债', '地方政府债': '地方债'})
BROKER_IDS = {f'经纪商{i}': name for i, name in BROKERS}
BROKER_NAMES = {name: name for _, name in BROKERS}
BROKER_NAMES.update({'上海国利': '国利', '上海国际货币': '国际', '上田八木': '上田'})
BROKER_NAMES.update({name + suffix: canonical for name, canonical in list(BROKER_NAMES.items())
                     for suffix in ('货币经纪有限公司', '货币经纪有限责任公司')})
MARKET_WIDE = re.compile(r'全市场|全部债券|所有债券|所有报价|全部报价')

def _terms(values):
    names = '|'.join(re.escape(v) for v in sorted(values, key=len, reverse=True))
    return re.compile(r'(?:(?<![0-9])(?:' + names + r')(?![0-9])|(?:' + names + r')(?=的|最新|最优|报的|报价|方向|经纪))', re.I)

BROKER = _terms(BROKER_NAMES)
BOND_TYPE = _terms(TYPE_NAMES)
FILLER = re.compile(
    r'全部债券|所有债券|所有报价|全部报价|这类券|这类|每只券|仅|按照|进行|排列|对应|顺序|报的|这边|侧|'
    r'有哪些|哪些|给我|分别|剩余期限|剩余年限|期限|年限|清算速度|清算|债券类别|债券类型|各方向|双向|方向|'
    r'经纪商|经纪|全市场|行情|报盘|最新|最优|报价|收益率|的债券|债券|排序|由低到高|从低到高|由高到低|从高到低|'
    r'查一下|帮我|只看|仅看|只要|只查|查询|查券|看看|查看|列出|我想看|我想|我只|我|按|看|查|的|在|为|介于|之间|以内|'
    r'[\s,，。；;：:/、？?()]+'
)


@dataclass(frozen=True)
class QuoteConditions:
    brokers: tuple = ()
    min_years: float | None = None
    max_years: float | None = None
    bond_types: tuple = ()
    sides: tuple = ('bid', 'ofr')
    direction_given: bool = False
    market_wide: bool = False

    @property
    def broker(self):
        return self.brokers[0] if len(self.brokers) == 1 else None

    @property
    def bond_type(self):
        return self.bond_types[0] if len(self.bond_types) == 1 else None

    @property
    def active(self):
        return bool(self.brokers or self.min_years is not None or self.bond_types or self.direction_given or self.market_wide)

    def label(self):
        parts = ["/".join(self.brokers), "/".join(self.bond_types)]
        if self.min_years is not None:
            parts.append(f'剩余期限 {self.min_years:g} 年（含）至 {self.max_years:g} 年（不含）')
        return ' · '.join(p for p in parts if p)


def _selected(pattern, mapping, text):
    return tuple(dict.fromkeys(mapping[m.group().upper() if m.group().isascii() else m.group()]
                               for m in pattern.finditer(text)))


def parse_conditions(text):
    text = unicodedata.normalize('NFKC', text)
    bounds = {(float(lo), float(hi)) for lo, hi in TENOR.findall(text)}
    if len(bounds) > 1 or any(lo >= hi for lo, hi in bounds):
        raise ValueError('请明确一个有效的剩余期限范围，下限须小于上限')
    lo, hi = next(iter(bounds), (None, None))
    sides = tuple(side for side, pattern in DIRECTIONS.items() if pattern.search(text))
    terms = TENOR.sub(' ', text)
    return QuoteConditions(_selected(BROKER, BROKER_NAMES, terms), lo, hi, _selected(BOND_TYPE, TYPE_NAMES, terms),
                           sides or ('bid', 'ofr'), bool(sides), bool(MARKET_WIDE.search(text)) or bool(CLEARING.search(text) and not bond_keyword(text)))


def bond_keyword(text):
    """Remove conditions from search words without altering a bond name or code."""
    text = unicodedata.normalize('NFKC', text)
    for pattern in (TENOR, BROKER, BOND_TYPE, CLEARING, *DIRECTIONS.values()):
        text = pattern.sub(' ', text)
    words = FILLER.sub(' ', text).strip(' _').split()
    return ' '.join(w for w in words if w not in ('和', '与', '或', '及', '以及', '或者', '期', '债', '券', '范围', '某一', '一下'))


def broker_matches(source, wanted):
    if not wanted:
        return True
    label = str(source or '').strip()
    broker = BROKER_IDS.get(label, BROKER_NAMES.get(label, label))
    if broker not in wanted:
        for suffix in ('货币经纪有限责任公司', '货币经纪有限公司', '货币经纪', '经纪'):
            if label.endswith(suffix):
                short = label.removesuffix(suffix)
                broker = BROKER_NAMES.get(short, short)
                break
    return broker in wanted


def matching_quotes(quotes, conditions, clearings):
    for quote in quotes:
        if not broker_matches(quote.get('broker') or quote.get('source'), conditions.brokers):
            continue
        if clearings is not None and quote.get('clearing') not in clearings:
            continue
        if any(quote.get(side) is not None for side in conditions.sides):
            yield quote
