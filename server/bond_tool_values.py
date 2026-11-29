"""债券公开工具的字段契约、请求校验和数值格式。"""
from datetime import date
from decimal import Decimal
import re


MASTER_FIELDS = ('remaining_days', 'tenor_basis', 'maturity_date', 'exercise_date', 'balance',
                 'balance_unit', 'balance_date', 'coupon_type', 'coupon_rate_pct', 'issuer_id',
                 'bond_type', 'industry', 'bond_rating', 'issuer_rating')
VALUATION_FIELDS = ('provider', 'basis', 'yield_pct', 'clean_price', 'dirty_price', 'duration',
                    'valuation_date', 'published_at')
ISSUER_FIELDS = ('uscc', 'full_name', 'short_name', 'aliases', 'former_names', 'registered_region',
                 'region_code', 'ownership', 'industry', 'issuer_rating')
QUOTE_FIELDS = ('side', 'quote_type', 'raw_value', 'yield_pct', 'yield_basis', 'volume', 'volume_unit',
                'broker_id', 'broker_name', 'firmness', 'settlement_date', 'settlement_text',
                'source_updated_at', 'captured_at', 'last_confirmed_active_at', 'timestamp_scope',
                'status', 'freshness', 'quote_id', 'version', 'source_ref', 'quality')
COMPARE_FIELDS = ('remaining_days', 'balance', 'coupon_rate_pct', 'valuation_yield_pct',
                  'bid_yield_pct', 'ofr_yield_pct', 'bond_rating', 'issuer_rating', 'industry', 'bond_type')
CONVENTION = 'ACT/365F-compounded-v1'


class InputError(ValueError):
    pass


def closed(value, allowed, required=()):
    if not isinstance(value, dict) or set(value) - set(allowed):
        raise InputError('未知字段或对象格式无效')
    if any(key not in value for key in required):
        raise InputError('缺少必填请求字段')


def text_value(value, maximum=100):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise InputError('字符串格式无效')
    return value


def number(value, positive=False):
    if not isinstance(value, str) or not re.fullmatch(r'-?\d{1,12}(?:\.\d{1,40})?', value):
        raise InputError('数值须为有限十进制字符串')
    result = Decimal(value)
    if positive and result <= 0:
        raise InputError('数值必须为正')
    return result


def iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise InputError('日期须为ISO日期')
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise InputError('日期无效') from None


def integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InputError('整数超出允许范围')
    return value


def enum(value, values):
    if value not in values:
        raise InputError('枚举值无效')
    return value


def strings(value, allowed=None):
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise InputError('数组须含1至20项')
    for item in value:
        text_value(item)
        if allowed is not None:
            enum(item, allowed)
    if len(set(value)) != len(value):
        raise InputError('数组不允许重复项')


def decimal_text(value):
    return format(value, 'f')


def string_fields(row, keys):
    return {k: row.get(k) if isinstance(row.get(k), str) else None for k in keys}


def public_fact_value(field, value):
    """Supplier values may be malformed; only declared public types survive."""
    try:
        if field in ('balance', 'coupon_rate_pct', 'yield_pct', 'clean_price', 'dirty_price', 'duration'):
            number(value)
        elif field == 'remaining_days':
            integer(value, 0, 365250)
        elif field in ('industry', 'bond_rating', 'issuer_rating'):
            if not isinstance(value, dict):
                return None
            keys = ('scheme', 'level', 'code') if field == 'industry' else ('agency', 'scale', 'value', 'rating_date')
            result = string_fields(value, keys)
            if field.endswith('rating') and result['rating_date'] is not None:
                iso_date(result['rating_date'])
            return result
        elif field in ('aliases', 'former_names'):
            if not isinstance(value, list):
                return None
            return [item if isinstance(item, str) else string_fields(item, ('name', 'valid_from', 'valid_to'))
                    for item in value if isinstance(item, (str, dict))]
        else:
            text_value(value, 500)
            if field.endswith('_date'):
                iso_date(value)
    except InputError:
        return None
    return value


def missing_inputs(values, keys, response):
    absent = [key for key in keys if values.get(key) is None]
    if absent:
        response['status'] = 'partial'
        response['missing_fields'] = absent
        response['data']['missing_inputs'] = absent
        response['warnings'].append(dict(code='MISSING_INPUTS', fields=absent))
    return bool(absent)


def unsupported(response, code, fields):
    response['status'] = 'unsupported'
    response['warnings'].append(dict(code=code, fields=fields))
