"""债券计算的输入、已核实条款以及不需要现金流贴现的运算。"""
from copy import deepcopy

from .bond_cashflows import CASHFLOW_FIELDS, accrued_interest, price_cashflows
from .bond_tool_values import InputError, closed, decimal_text, enum, iso_date, missing_inputs, number, text_value
from .domain import goal


ACCRUED_FIELDS = ('accrued_interest_per_100', 'accrued_interest_settlement_date')
COUPON_FIELDS = ('annual_coupon_per_100', 'coupon_basis')
VERIFIED_CASHFLOWS = tuple(key for key in CASHFLOW_FIELDS if key != 'settlement_date')
TERM_FIELDS = set(CASHFLOW_FIELDS) | set(ACCRUED_FIELDS)
OPERATION_FIELDS = {
    'yield_gap': {'our_side', 'limit_yield_pct', 'peer_side', 'peer_yield_pct', 'same_basis', 'quote_type',
                  'yield_basis', 'peer_yield_basis', 'settlement_date', 'peer_settlement_date',
                  'source_ref', 'authorization_ref'},
    'clean_dirty': {'clean_price_per_100', 'dirty_price_per_100', 'settlement_date', *ACCRUED_FIELDS},
    'current_yield': {'clean_price_per_100', *COUPON_FIELDS},
    'price_from_yield': TERM_FIELDS | {'yield_pct'},
    'yield_from_price': TERM_FIELDS | {'price_type', 'price_per_100'},
}
REQUIRED_TERMS = {
    'price_from_yield': VERIFIED_CASHFLOWS, 'yield_from_price': VERIFIED_CASHFLOWS,
    'clean_dirty': ACCRUED_FIELDS, 'current_yield': COUPON_FIELDS,
}


def _verified_inputs(operation, inputs, response, snapshot_for):
    if missing_inputs(inputs, ('bond_id', 'terms_snapshot_id'), response):
        return None
    text_value(inputs['bond_id'])
    text_value(inputs['terms_snapshot_id'])
    snapshot = snapshot_for(response)
    terms = snapshot.load_bond_terms(inputs['bond_id'], inputs['terms_snapshot_id'])
    if terms is None or terms.get('quality') != 'verified' or terms.get('source_ref') not in {s['id'] for s in response['sources']}:
        response['status'] = 'partial'
        response['missing_fields'] = ['verified_bond_terms']
        response['data']['missing_inputs'] = ['verified_bond_terms']
        return None
    if any(k in inputs and k in terms and inputs[k] != terms[k] for k in TERM_FIELDS.union(COUPON_FIELDS)):
        raise InputError('输入与已验收条款快照冲突')
    # Verified metadata alone does not authorize a caller to invent absent terms.
    if missing_inputs(terms, REQUIRED_TERMS[operation], response):
        return None
    if any(key in inputs and key not in terms for key in ACCRUED_FIELDS):
        raise InputError('真实券应计利息须来自已验收条款快照')
    merged = {**{k: deepcopy(v) for k, v in terms.items() if k in OPERATION_FIELDS[operation]}, **inputs}
    response['data']['inputs_used'] = deepcopy(merged)
    return merged


def _yield_gap(inputs, response):
    if missing_inputs(inputs, ('our_side', 'limit_yield_pct', 'peer_side', 'peer_yield_pct', 'same_basis'), response):
        return
    enum(inputs['our_side'], ('BUY', 'SELL'))
    enum(inputs['peer_side'], ('bid', 'ofr'))
    number(inputs['limit_yield_pct'])
    number(inputs['peer_yield_pct'])
    if type(inputs['same_basis']) is not bool:
        raise InputError('same_basis须为布尔值')
    if 'quote_type' in inputs:
        enum(inputs['quote_type'], ('yield', 'clean_price', 'dirty_price', 'spread', 'unknown'))
    for key in ('yield_basis', 'peer_yield_basis'):
        if key in inputs:
            enum(inputs[key], ('maturity', 'exercise', 'recommended', 'unknown'))
    for key in ('settlement_date', 'peer_settlement_date'):
        if key in inputs:
            iso_date(inputs[key])
    for key in ('source_ref', 'authorization_ref'):
        if key in inputs:
            text_value(inputs[key])
    comparable = inputs['same_basis'] and inputs.get('quote_type', 'yield') == 'yield'
    if inputs.get('yield_basis') == 'unknown' or inputs.get('peer_yield_basis') == 'unknown':
        comparable = False
    for a, b in (('yield_basis', 'peer_yield_basis'), ('settlement_date', 'peer_settlement_date')):
        if a in inputs or b in inputs:
            comparable = comparable and inputs.get(a) is not None and inputs.get(a) == inputs.get(b)
    try:
        result = goal(inputs['our_side'], inputs['limit_yield_pct'], inputs['peer_side'], inputs['peer_yield_pct'], valid=comparable)
    except ValueError as exc:
        raise InputError(str(exc)) from None
    response['data'].update(result=result, units={'raw_gap_bp': 'BP', 'remaining_gap_bp': 'BP'})
    if result['raw_gap_bp'] is None:
        response['status'] = 'partial'
        response['warnings'].append(dict(code='INCOMPARABLE', fields=['peer_side', 'same_basis']))


def _current_yield(inputs, response):
    if missing_inputs(inputs, ('annual_coupon_per_100', 'clean_price_per_100', 'coupon_basis'), response):
        return
    enum(inputs['coupon_basis'], ('fixed_annual',))
    coupon = number(inputs['annual_coupon_per_100'])
    if coupon < 0:
        raise InputError('年息不得为负')
    result = coupon / number(inputs['clean_price_per_100'], True) * 100
    response['data'].update(result={'current_yield_pct': decimal_text(result), 'name': '当期收益率'}, units={'current_yield_pct': 'percent'})


def _clean_dirty(inputs, response):
    if ('clean_price_per_100' in inputs) == ('dirty_price_per_100' in inputs):
        raise InputError('净价或全价须且只能提供一个')
    if missing_inputs(inputs, ('settlement_date', *ACCRUED_FIELDS), response):
        return
    accrued = accrued_interest(inputs)
    if 'clean_price_per_100' in inputs:
        clean = number(inputs['clean_price_per_100'], True)
        dirty = clean + accrued
    else:
        dirty = number(inputs['dirty_price_per_100'], True)
        clean = dirty - accrued
    if clean <= 0 or dirty <= 0:
        raise InputError('换算后价格必须为正')
    response['data'].update(result={'clean_price_per_100': decimal_text(clean), 'dirty_price_per_100': decimal_text(dirty), 'accrued_interest_per_100': decimal_text(accrued)}, units={'prices': 'price_per_100'})


def calculate(request, response, snapshot_for):
    closed(request, ('schema_version', 'operation', 'inputs'), ('operation', 'inputs'))
    operation = enum(request['operation'], tuple(OPERATION_FIELDS))
    inputs = request['inputs']
    closed(inputs, OPERATION_FIELDS[operation] | {'hypothetical', 'bond_id', 'terms_snapshot_id'})
    if 'hypothetical' in inputs and type(inputs['hypothetical']) is not bool:
        raise InputError('hypothetical须为布尔值')
    if inputs.get('hypothetical') is True and any(k in inputs for k in ('bond_id', 'terms_snapshot_id')):
        raise InputError('假设计算不能声称真实条款快照')
    response['data'] = dict(method=operation, version='1', inputs_used=deepcopy(inputs), result=None,
        units={}, assumptions=[], missing_inputs=[], usage='analysis_only', hypothetical=inputs.get('hypothetical', False),
        quality='user_supplied' if inputs.get('hypothetical') else 'derived')
    # 价差只比较来价与边界，不读取条款，也不为它添加条款缺失的告警。
    if operation == 'yield_gap':
        return _yield_gap(inputs, response)
    if not inputs.get('hypothetical'):
        inputs = _verified_inputs(operation, inputs, response, snapshot_for)
        if inputs is None:
            return
    if operation == 'current_yield':
        return _current_yield(inputs, response)
    if operation == 'clean_dirty':
        return _clean_dirty(inputs, response)
    price_cashflows(operation, inputs, response)
