"""相似券以已核实的同口径事实筛选、比较并分页。"""
from decimal import Decimal, DecimalException

from .bond_lookup import identity, page_rows, project
from .bond_tool_values import MASTER_FIELDS, InputError, decimal_text, iso_date, public_fact_value


def _verified_source(fact, source_ids):
    return (isinstance(fact, dict) and fact.get('quality') == 'verified'
            and isinstance(fact.get('source_ref'), str) and fact['source_ref'] in source_ids)


def _known(row, field, source_ids, as_of):
    raw = (row.get('master') or {}).get(field)
    if not _verified_source(raw, source_ids):
        return None
    observed = raw.get('as_of')
    try:
        if not isinstance(observed, str) or iso_date(observed[:10]) > as_of:
            return None
    except InputError:
        return None
    return public_fact_value(field, raw.get('value'))


def _classification_matches(value, condition, dimensions, field, allowed, as_of=None):
    required = (*dimensions, field, 'rating_date') if as_of else (*dimensions, field)
    if not isinstance(value, dict) or any(value.get(k) is None for k in required):
        return None
    return (all(value[k] == condition[k] for k in dimensions) and value[field] in condition[allowed]
            and (as_of is None or iso_date(value['rating_date']) <= as_of))


def similar(request, snapshot, response):
    anchors = snapshot.lookup_bonds(request['anchor_bond_id'])
    if len(anchors) != 1:
        response['status'] = 'ambiguous' if anchors else 'not_found'
        return
    anchor = anchors[0]
    as_of = iso_date(request.get('as_of_date', snapshot.as_of[:10]))
    date_field = 'maturity_date' if request['tenor_basis'] == 'maturity' else 'exercise_date'
    source_ids = {source['id'] for source in response['sources']}

    def known(row, field):
        return _known(row, field, source_ids, as_of)

    def days(row):
        # _known 已过滤无效日期及截至日以后的事实。
        value = known(row, date_field)
        return (iso_date(value) - as_of).days if value else None

    anchor_days = days(anchor)
    anchor_issuer = known(anchor, 'issuer_id')
    compare_quotes = any(field in ('bid_yield_pct', 'ofr_yield_pct') for field in request['compare_fields'])
    anchor_best = None
    excluded, unknown, candidates = {}, {}, []
    for row in snapshot.search_bonds():
        if row.get('bond_id') == request['anchor_bond_id']:
            continue
        tenor = days(row)
        checks = {'remaining_days': None if tenor is None else request['remaining_days']['min'] <= tenor <= request['remaining_days']['max']}
        if request['issuer_scope'] != 'any':
            issuer = known(row, 'issuer_id')
            checks['issuer_id'] = None if issuer is None or anchor_issuer is None else (issuer == anchor_issuer if request['issuer_scope'] == 'same' else issuer != anchor_issuer)
        if 'bond_types' in request:
            value = known(row, 'bond_type')
            checks['bond_type'] = None if value is None else value in request['bond_types']
        if 'industry' in request:
            value, condition = known(row, 'industry'), request['industry']
            checks['industry'] = _classification_matches(value, condition, ('scheme', 'level'), 'code', 'codes')
        if 'rating' in request:
            condition = request['rating']
            field = condition['scope'] + '_rating'
            value = known(row, field)
            checks[field] = _classification_matches(value, condition, ('agency', 'scale'), 'value', 'allowed_values', as_of)
        for field, passed in checks.items():
            counts = unknown if passed is None else excluded if not passed else None
            if counts is not None:
                counts[field] = counts.get(field, 0) + 1
        if not all(value is True for value in checks.values()):
            continue
        public = project(row, response, ['master', 'valuation', 'quotes'], source_ids=source_ids, quote_day=as_of)
        # 双边比较复用已展示的候选最优；首个命中的候选需要报价比较时才投影锚券。
        if compare_quotes and anchor_best is None:
            anchor_best = project(anchor, response, ['quotes'], source_ids=source_ids, quote_day=as_of)['best']
        comparisons = {
            field: _compare(field, anchor, row, known, as_of, source_ids, anchor_days, tenor, anchor_best, public['best'])
            for field in request['compare_fields']
        }
        candidates.append({**public['identity'], 'hard_filters': checks, 'remaining_days': tenor,
                           'tenor_distance': abs(tenor - anchor_days) if anchor_days is not None else None,
                           'comparisons': comparisons, 'facts': public})
    if request.get('sort') == ['code']:
        candidates.sort(key=lambda r: (r['code'] or '', r['bond_id']))
    else:
        candidates.sort(key=lambda r: (r['tenor_distance'] is None, r['tenor_distance'] or 0, r['code'] or '', r['bond_id']))
    page, more, cursor = page_rows(candidates, request, snapshot)
    response['data'] = dict(anchor=identity(anchor), criteria_applied={k: v for k, v in request.items() if k not in ('cursor', 'schema_version')},
        as_of_date=as_of.isoformat(), candidates=page, total=len(candidates), has_more=more, cursor=cursor,
        excluded_counts=excluded, unknown_counts=unknown, relaxation_options=[])
    if unknown or response['missing_fields'] or response['warnings']:
        response['status'] = 'partial'
    response['missing_fields'] = sorted(set(response['missing_fields']))


def _compare(field, anchor, row, known, as_of, source_ids, anchor_days, tenor, anchor_best, candidate_best):
    left = right = None
    reason = 'MISSING_OR_UNVERIFIED'
    if field == 'remaining_days':
        left, right = anchor_days, tenor
    elif field in MASTER_FIELDS:
        left, right = known(anchor, field), known(row, field)
        if field == 'balance':
            for key in ('balance_unit', 'balance_date'):
                unit_or_date = known(anchor, key)
                if unit_or_date is None or unit_or_date != known(row, key):
                    left = right = None
                    reason = 'BALANCE_UNIT_OR_DATE_NOT_COMPARABLE'
                    break
        if field in ('industry', 'bond_rating', 'issuer_rating') and left is not None and right is not None:
            keys = ('scheme', 'level') if field == 'industry' else ('agency', 'scale', 'rating_date')
            if any(left.get(k) is None or left.get(k) != right.get(k) for k in keys):
                left = right = None
                reason = 'CLASSIFICATION_NOT_COMPARABLE'
    elif field == 'valuation_yield_pct':
        a, b = anchor.get('valuation', {}), row.get('valuation', {})
        required = ('provider', 'basis', 'valuation_date', 'yield_pct')
        valid = all(_verified_source(values.get(k), source_ids) and values[k].get('value') is not None
                    for values in (a, b) for k in required)
        if valid and all(a[k]['value'] == b[k]['value'] for k in required[:-1]) and a['basis']['value'] != 'unknown':
            try:
                if iso_date(a['valuation_date']['value']) <= as_of:
                    left = public_fact_value('yield_pct', a['yield_pct']['value'])
                    right = public_fact_value('yield_pct', b['yield_pct']['value'])
            except InputError:
                pass
        else:
            reason = 'VALUATION_DATE_OR_BASIS_NOT_COMPARABLE'
    else:
        side = 'bid' if field == 'bid_yield_pct' else 'ofr'
        a, b = anchor_best[side], candidate_best[side]
        if a and b and all(a[k] == b[k] for k in ('yield_basis', 'settlement_date')):
            left, right = a['yield_pct'], b['yield_pct']
        else:
            reason = 'QUOTE_DATE_OR_BASIS_NOT_COMPARABLE'
    comparable = left is not None and right is not None
    result = dict(comparable=comparable, anchor_value=left, candidate_value=right, reason=None if comparable else reason, difference=None)
    if comparable and field in ('remaining_days', 'balance', 'coupon_rate_pct', 'valuation_yield_pct', 'bid_yield_pct', 'ofr_yield_pct'):
        try:
            result['difference'] = decimal_text(Decimal(str(right)) - Decimal(str(left)))
            if field.endswith('yield_pct'):
                result['difference_bp'] = decimal_text((Decimal(right) - Decimal(left)) * 100)
        except DecimalException:
            result.update(comparable=False, reason='INVALID_NUMERIC_FACT')
    return result
