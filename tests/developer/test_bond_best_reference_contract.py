"""用公开工具入口核对报价分组、跨券比较和来源核验的工作量。"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from server.bond_tools import BondTools
from server.reference_data import ReferenceSnapshot


DAY = '2024-02-29'
QUOTE_COMPARISONS = ('bid_yield_pct', 'ofr_yield_pct')


def fact(value, source='primary'):
    return {'value': value, 'quality': 'verified', 'source_ref': source, 'as_of': DAY}


def quote(side, price, basis='maturity', settlement=DAY, identity=None):
    return {
        'quote_id': identity or side, 'side': side, 'quote_type': 'yield',
        'raw_value': price, 'yield_pct': price, 'yield_basis': basis,
        'settlement_date': settlement, 'source_ref': 'primary', 'quality': 'verified',
        'freshness': 'fresh', 'status': 'active', 'source_updated_at': DAY + 'T08:30:00Z',
    }


def bond(identity, quotes):
    return {
        'bond_id': identity, 'market': 'IB', 'code': identity, 'name': identity,
        'master': {'maturity_date': fact('2025-02-28'), 'issuer_id': fact('issuer')},
        'valuation': {name: fact(value) for name, value in (
            ('provider', 'desk'), ('basis', 'maturity'), ('valuation_date', DAY), ('yield_pct', '3.25'))},
        'quotes': quotes,
    }


def service(rows, sources=None):
    snapshot = ReferenceSnapshot('frozen', DAY, sources=sources or [{'id': 'primary'}], bonds=rows)
    return BondTools(SimpleNamespace(snapshot=lambda: snapshot))


def info(tools, include=('quotes',)):
    return tools.invoke('bond_info', {'schema_version': '1', 'mode': 'get', 'bond_id': 'anchor',
                                     'include': list(include)})


def compare(tools, fields=QUOTE_COMPARISONS):
    return tools.invoke('similar_bonds', {
        'schema_version': '1', 'anchor_bond_id': 'anchor', 'as_of_date': DAY, 'tenor_basis': 'maturity',
        'remaining_days': {'min': 0, 'max': 400}, 'issuer_scope': 'any', 'compare_fields': list(fields),
        'limit': 20,
    })


@pytest.mark.parametrize('basis,settlement', [
    ('unknown', DAY), ('', DAY), (None, DAY), ('vendor-opaque', DAY), (' maturity ', DAY),
    ('maturity', ''), ('maturity', None), ('maturity', '2024-02-30'),
    ('exercise', '2023-02-29'), ('maturity', '20240229'), ('recommended', DAY + 'T00:00:00Z'),
])
def test_unusable_basis_or_date_keeps_quotes_out_of_best_and_comparisons(basis, settlement):
    def rows():
        return [quote('bid', '2.10', basis, settlement), quote('ofr', '2.40', basis, settlement)]

    tools = service([bond('anchor', rows()), bond('candidate', rows())])
    lookup = info(tools)
    assert lookup['status'] == 'ok'
    assert [(q['side'], q['raw_value'], q['yield_basis'], q['settlement_date'])
            for q in lookup['data']['quotes']] == [('bid', '2.10', basis, settlement),
                                                   ('ofr', '2.40', basis, settlement)]
    assert lookup['data']['best'] == {'bid': None, 'ofr': None, 'groups': []}
    comparison = compare(tools)['data']['candidates'][0]['comparisons']
    for field in QUOTE_COMPARISONS:
        row = comparison[field]
        assert not row['comparable'] and row['difference'] is None
        assert row['reason'] == 'QUOTE_DATE_OR_BASIS_NOT_COMPARABLE'


@pytest.mark.parametrize('basis', ['maturity', 'exercise', 'recommended'])
def test_supported_basis_and_leap_date_keep_best_side_and_exact_decimal_difference(basis):
    a = [quote('bid', '2.20000000012', basis), quote('ofr', '2.40000000001', basis)]
    b = [quote('bid', '2.23000000011', basis, identity='b0'),
         quote('bid', '2.22000000011', basis, identity='b1'),
         quote('ofr', '2.39000000001', basis, identity='o0'),
         quote('ofr', '2.42000000002', basis, identity='o1')]
    tools = service([bond('anchor', a), bond('candidate', b)])
    lookup = info(tools)['data']
    assert [(g['yield_basis'], g['settlement_date']) for g in lookup['best']['groups']] == [(basis, DAY)]
    found = compare(tools)['data']['candidates'][0]['comparisons']
    assert list(found) == list(QUOTE_COMPARISONS)
    for field, left, right in zip(QUOTE_COMPARISONS, a, [b[1], b[3]]):
        result = found[field]
        assert result['comparable'] and result['reason'] is None
        assert result['anchor_value'] == left['yield_pct'] and result['candidate_value'] == right['yield_pct']
        assert Decimal(result['difference_bp']) == (Decimal(right['yield_pct']) - Decimal(left['yield_pct'])) * 100


def test_mixed_valid_bases_do_not_create_one_cross_basis_best():
    tools = service([bond('anchor', [
        quote('bid', '2.10'), quote('ofr', '2.20', 'exercise'),
        quote('ofr', '8.80', 'unknown')])])
    data = info(tools)['data']
    assert len(data['quotes']) == 3
    assert [(g['yield_basis'], g['settlement_date']) for g in data['best']['groups']] == [
        ('maturity', DAY), ('exercise', DAY)]
    assert data['best']['bid'] is None and data['best']['ofr'] is None


def test_absent_source_preserves_fact_warning_and_quote_quality():
    anchor = bond('anchor', [dict(quote('bid', '2.10'), source_ref='absent')])
    anchor['master']['issuer_id'] = fact('issuer', 'absent')
    result = info(service([anchor]), include=('master', 'quotes'))
    assert result['status'] == 'partial'
    assert result['warnings'] == [{'code': 'MISSING_SOURCE', 'fields': ['master.issuer_id']}]
    assert result['data']['master']['issuer_id']['quality'] == 'source_unverified'
    assert result['data']['quotes'][0]['raw_value'] == '2.10'
    assert result['data']['quotes'][0]['yield_pct'] is None
    assert result['data']['best']['groups'] == []


class UnusedSourceId(str):
    """记录与业务无关来源的哈希/相等比较次数，避开计时、私有函数名和缓存实现约束。"""
    def __new__(cls, value, counts):
        instance = super().__new__(cls, value)
        instance.counts = counts
        return instance

    def __deepcopy__(self, memo):
        return self

    def __hash__(self):
        self.counts[0] += 1
        return super().__hash__()

    def __eq__(self, other):
        self.counts[0] += 1
        return super().__eq__(other)


@pytest.mark.parametrize('with_quotes', [False, True])
def test_source_validation_cost_stays_bounded_as_candidates_grow(with_quotes):
    def unrelated_id_touches(count):
        touches = [0]
        sources = [{'id': UnusedSourceId(f'inert-{i}', touches)} for i in range(16)]
        sources.append({'id': 'primary'})
        both = [quote('bid', '2.10'), quote('ofr', '2.20')] if with_quotes else []
        rows = [bond('anchor', both)] + [bond(f'bond-{i:02d}', both) for i in range(count)]
        fields = (*QUOTE_COMPARISONS, 'valuation_yield_pct')
        data = compare(service(rows, sources), fields)['data']
        assert len(data['candidates']) == count
        for c in data['candidates']:
            assert c['comparisons']['valuation_yield_pct']['comparable']
            for field in QUOTE_COMPARISONS:
                assert c['comparisons'][field]['comparable'] is with_quotes
        return touches[0]

    single, multiple = unrelated_id_touches(1), unrelated_id_touches(12)
    # 允许固定的校验、快照复制及索引开销。增加 11 只候选不应逐只重访 16 个无关来源。
    assert multiple <= single + 16
