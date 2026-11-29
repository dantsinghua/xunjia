"""Four bounded analysis-only tools; no account data or sending capability."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import DecimalException
from uuid import uuid4

from .bond_calc import calculate
from .bond_comparison import similar
from .bond_lookup import lookup
# 此入口保留公开字段常量和校验函数的原导入路径。
from .bond_tool_values import (
    COMPARE_FIELDS, CONVENTION, ISSUER_FIELDS, MASTER_FIELDS, QUOTE_FIELDS, VALUATION_FIELDS,
    InputError, closed, decimal_text, enum, integer, iso_date, number, public_fact_value,
    string_fields, strings, text_value,
)
from .reference_data import ReferenceDataUnavailable, ReferenceSnapshot, UnconfiguredReferenceData


class BondTools:
    def __init__(self, provider=None):
        self.provider = provider if provider is not None else UnconfiguredReferenceData()

    def invoke(self, name, arguments):
        response = dict(schema_version='1', status='ok', request_id=str(uuid4()), snapshot_id=None,
                        generated_at=datetime.now(timezone.utc).isoformat(), as_of=None, data=None,
                        missing_fields=[], warnings=[], sources=[], usage='analysis_only')
        try:
            if not isinstance(arguments, dict) or arguments.get('schema_version') != '1':
                raise InputError('schema_version须为1')
            if name not in ('bond_info', 'similar_bonds', 'issuer_info', 'bond_calc'):
                raise InputError('未知工具')
            request = deepcopy(arguments)
            if name == 'bond_calc':
                calculate(request, response, self._snapshot)
            else:
                self._validate_query(name, request)
                snapshot = self._snapshot(response)
                if name == 'similar_bonds':
                    similar(request, snapshot, response)
                else:
                    lookup(name, request, snapshot, response)
        except InputError as exc:
            response.update(status='invalid_input', data=None)
            response['warnings'].append(dict(code='INVALID_INPUT', fields=[], message=str(exc)))
        except ReferenceDataUnavailable as exc:
            response.update(status='unavailable', data=None)
            code = 'NOT_CONFIGURED' if str(exc) == 'NOT_CONFIGURED' else 'SOURCE_UNAVAILABLE'
            response['warnings'].append(dict(code=code, fields=[]))
        except (DecimalException, OverflowError):
            response.update(status='unsupported', data=None)
            response['warnings'].append(dict(code='NUMERIC_DOMAIN', fields=[]))
        return response

    def _snapshot(self, response):
        try:
            snapshot = deepcopy(self.provider.snapshot())
        except ReferenceDataUnavailable:
            raise
        except Exception:
            raise ReferenceDataUnavailable('SOURCE_UNAVAILABLE') from None
        if (not isinstance(snapshot, ReferenceSnapshot) or not isinstance(snapshot.snapshot_id, str)
                or not snapshot.snapshot_id or not isinstance(snapshot.as_of, str)):
            raise ReferenceDataUnavailable('INVALID_SNAPSHOT')
        try:
            iso_date(snapshot.as_of[:10])
            if len(snapshot.as_of)>10 and datetime.fromisoformat(snapshot.as_of.replace('Z','+00:00')).utcoffset() is None:
                raise ValueError('missing snapshot time zone')
            if not isinstance(snapshot.sources, list) or not all(isinstance(s, dict) and isinstance(s.get('id'), str) and s['id'] for s in snapshot.sources):
                raise ValueError('invalid sources')
            for rows, id_key in ((snapshot.bonds, 'bond_id'), (snapshot.issuers, 'issuer_id')):
                if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get(id_key), str) and row[id_key] for row in rows):
                    raise ValueError('invalid records')
            for row in snapshot.bonds:
                if any(section in row and not isinstance(row[section], dict) for section in ('master', 'valuation')):
                    raise ValueError('invalid public facts')
                if 'quotes' in row and (not isinstance(row['quotes'], list) or not all(isinstance(q, dict) for q in row['quotes'])):
                    raise ValueError('invalid quotes')
            if not isinstance(snapshot.terms, dict) or not all(isinstance(k, str) and isinstance(v, dict) for k, v in snapshot.terms.items()):
                raise ValueError('invalid terms')
        except (ValueError, TypeError):
            raise ReferenceDataUnavailable('INVALID_SNAPSHOT') from None
        response.update(snapshot_id=snapshot.snapshot_id, as_of=snapshot.as_of)
        fields = ('id', 'origin', 'transport', 'dataset_version', 'as_of')
        response['sources'] = [string_fields(source, fields) for source in snapshot.sources]
        return snapshot

    def _validate_query(self, name, request):
        if name != 'similar_bonds':
            identity = 'bond_id' if name == 'bond_info' else 'issuer_id'
            allowed = {'schema_version', 'mode', 'query', identity, 'limit', 'cursor'}
            if name == 'bond_info':
                allowed |= {'market', 'include'}
            closed(request, allowed, ['mode'])
            enum(request['mode'], ('search', 'get'))
            field = 'query' if request['mode'] == 'search' else identity
            forbidden = identity if field == 'query' else 'query'
            text_value(request.get(field), 80 if field == 'query' else 100)
            if forbidden in request:
                raise InputError('search/get参数冲突')
            if 'market' in request:
                enum(request['market'], ('IB', 'SH', 'SZ', 'BJ'))
            if 'include' in request:
                strings(request['include'], ('master', 'valuation', 'quotes'))
            if request['mode'] == 'get' and any(k in request for k in ('limit', 'cursor')):
                raise InputError('get不支持分页')
        else:
            closed(request, ('schema_version', 'anchor_bond_id', 'as_of_date', 'tenor_basis',
                'remaining_days', 'issuer_scope', 'industry', 'bond_types', 'rating',
                'compare_fields', 'sort', 'limit', 'cursor'),
                ('anchor_bond_id', 'tenor_basis', 'remaining_days', 'issuer_scope', 'compare_fields'))
            text_value(request['anchor_bond_id'])
            enum(request['tenor_basis'], ('maturity', 'exercise'))
            enum(request['issuer_scope'], ('same', 'different', 'any'))
            closed(request['remaining_days'], ('min', 'max'), ('min', 'max'))
            low = integer(request['remaining_days']['min'], 0, 365250)
            integer(request['remaining_days']['max'], low, 365250)
            strings(request['compare_fields'], COMPARE_FIELDS)
            if 'as_of_date' in request:
                iso_date(request['as_of_date'])
            if 'bond_types' in request:
                strings(request['bond_types'])
            if 'industry' in request:
                closed(request['industry'], ('scheme', 'level', 'codes'), ('scheme', 'level', 'codes'))
                text_value(request['industry']['scheme']); text_value(request['industry']['level'])
                strings(request['industry']['codes'])
            if 'rating' in request:
                closed(request['rating'], ('scope', 'agency', 'scale', 'allowed_values'), ('scope', 'agency', 'scale', 'allowed_values'))
                enum(request['rating']['scope'], ('bond', 'issuer'))
                text_value(request['rating']['agency']); text_value(request['rating']['scale'])
                strings(request['rating']['allowed_values'])
            if request.get('sort', ['tenor_distance', 'code']) not in (['tenor_distance', 'code'], ['code']):
                raise InputError('排序无效')
        integer(request.get('limit', 10), 1, 20)
        if 'cursor' in request:
            text_value(request['cursor'], 1024)
