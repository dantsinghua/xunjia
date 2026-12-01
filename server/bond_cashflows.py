"""ACT/365F 贴现、应计利息和有界的到期收益率求根。"""
from decimal import Decimal, localcontext
import time

from .bond_tool_values import (
    CONVENTION, InputError, closed, decimal_text, enum, integer, iso_date, missing_inputs, number, unsupported,
)

CASHFLOW_FIELDS = ('bond_type', 'settlement_date', 'cashflows', 'convention',
                   'compounding_frequency', 'yield_basis', 'settlement_cashflow')
MAX_CASHFLOWS = 1000
# Wall-clock budget for one discounting/root-finding request on the token-free tool path.
COMPUTE_BUDGET_SECONDS = 2.0


class _BudgetExceeded(Exception):
    pass


def accrued_interest(inputs):
    if iso_date(inputs['settlement_date']) != iso_date(inputs['accrued_interest_settlement_date']):
        raise InputError('应计利息结算日不一致')
    return number(inputs['accrued_interest_per_100'])


def _solve_yield(dirty, frequency, cashflows, present_value, response):
    # Positive future cashflows imply one monotone root when price exceeds immediate cashflow.
    immediate = sum((amount for days, amount in cashflows if days == 0), Decimal(0))
    if dirty <= immediate:
        return unsupported(response, 'NO_LEGAL_ROOT', ['price_per_100'])
    low, high = Decimal(-100 * frequency) + Decimal('0.00000001'), Decimal(100)
    for _ in range(64):
        if present_value(high) <= dirty:
            break
        high *= 2
    else:
        return unsupported(response, 'NO_BRACKET', ['price_per_100'])
    if present_value(low) < dirty:
        return unsupported(response, 'NO_BRACKET', ['price_per_100'])
    for _ in range(256):
        y = (low + high) / 2
        value = present_value(y)
        if abs(value - dirty) <= Decimal('0.0000000001') and high - low <= Decimal('0.000000001'):
            return y
        if value > dirty:
            low = y
        else:
            high = y
    return unsupported(response, 'NO_CONVERGENCE', [])


def price_cashflows(operation, inputs, response):
    price_fields = ('yield_pct',) if operation == 'price_from_yield' else ('price_type', 'price_per_100')
    if missing_inputs(inputs, CASHFLOW_FIELDS + price_fields, response):
        return
    if inputs['bond_type'] not in ('fixed', 'zero_coupon') or inputs['convention'] != CONVENTION or inputs['yield_basis'] != 'maturity':
        return unsupported(response, 'UNSUPPORTED_CONVENTION_OR_BOND', ['bond_type', 'convention', 'yield_basis'])
    frequency = integer(inputs['compounding_frequency'], 1, 12)
    settlement = iso_date(inputs['settlement_date'])
    enum(inputs['settlement_cashflow'], ('include', 'exclude'))
    if not isinstance(inputs['cashflows'], list) or not 1 <= len(inputs['cashflows']) <= MAX_CASHFLOWS:
        raise InputError('现金流须为1至1000项完整数组')
    cashflows = []
    for flow in inputs['cashflows']:
        closed(flow, ('payment_date', 'amount_per_100'), ('payment_date', 'amount_per_100'))
        when, amount = iso_date(flow['payment_date']), number(flow['amount_per_100'], True)
        days = (when - settlement).days
        if days < 0 or (days == 0 and inputs['settlement_cashflow'] == 'exclude'):
            continue
        cashflows.append((days, amount))
    if not any(days > 0 for days, _ in cashflows):
        raise InputError('结算日后无有效现金流')
    accrued = None
    if inputs.get('accrued_interest_per_100') is not None:
        if missing_inputs(inputs, ('accrued_interest_settlement_date',), response):
            return
        accrued = accrued_interest(inputs)
    deadline = time.monotonic() + COMPUTE_BUDGET_SECONDS
    try:
        return _priced(operation, inputs, response, frequency, cashflows, accrued, deadline)
    except _BudgetExceeded:
        return unsupported(response, 'COMPUTE_BUDGET_EXCEEDED', ['cashflows'])


def _priced(operation, inputs, response, frequency, cashflows, accrued, deadline):
    with localcontext() as context:
        context.prec = 40
        def present_value(yield_pct):
            if time.monotonic() > deadline:
                raise _BudgetExceeded()
            base = 1 + yield_pct / (100 * frequency)
            if base <= 0:
                raise InputError('复利基数须为正')
            return sum((amount / context.power(base, Decimal(days) * frequency / 365) for days, amount in cashflows), Decimal(0))
        if operation == 'price_from_yield':
            y = number(inputs['yield_pct'])
            dirty = present_value(y)
        else:
            enum(inputs['price_type'], ('clean', 'dirty'))
            dirty = number(inputs['price_per_100'], True)
            if inputs['price_type'] == 'clean':
                if accrued is None:
                    missing_inputs(inputs, ('accrued_interest_per_100',), response)
                    return
                dirty += accrued
            y = _solve_yield(dirty, frequency, cashflows, present_value, response)
            if y is None:
                return
        clean = dirty - accrued if accrued is not None else None
        if clean is not None and clean <= 0:
            raise InputError('净价必须为正')
        result = dict(dirty_price_per_100=decimal_text(dirty), clean_price_per_100=decimal_text(clean) if clean is not None else None,
                      accrued_interest_per_100=decimal_text(accrued) if accrued is not None else None,
                      yield_pct=decimal_text(y), solver_status='converged' if operation == 'yield_from_price' else 'not_needed')
    response['data'].update(method=CONVENTION, result=result, units={'prices': 'price_per_100', 'yield_pct': 'percent'},
        assumptions=['Explicit supplied cashflows; ACT/365F; periodic compounding; no taxes or transaction fees.'])
    if accrued is None:
        response['status'] = 'partial'
        response['data']['missing_inputs'] = ['accrued_interest_per_100']
        response['missing_fields'] = ['clean_price_per_100', 'accrued_interest_per_100']
