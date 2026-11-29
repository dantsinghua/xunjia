"""公开债券和发行人查询，以及快照内稳定分页。"""
import base64
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
import difflib
import hashlib
import json

from .bond_tool_values import (
    ISSUER_FIELDS, MASTER_FIELDS, QUOTE_FIELDS, VALUATION_FIELDS,
    InputError, integer, iso_date, number, public_fact_value, string_fields,
)

MATCH_ORDER = ('exact', 'substring', 'fuzzy')
COMPARABLE_YIELD_BASES = ('maturity', 'exercise', 'recommended')


def _fact(raw, path, response, source_ids):
    empty = dict(value=None, quality='missing', source_ref=None, as_of=None, missing_reason='NOT_PROVIDED')
    if not isinstance(raw, dict) or raw.get('value') is None:
        response['missing_fields'].append(path)
        return empty
    result = string_fields(raw, empty)
    result['value'] = public_fact_value(path.rsplit('.', 1)[-1], raw['value'])
    if result['value'] is None or raw.get('quality') not in ('verified', 'source_unverified', 'derived', 'user_supplied'):
        response['missing_fields'].append(path)
        return empty
    if result['source_ref'] not in source_ids:
        result.update(quality='source_unverified', source_ref=None)
        response['warnings'].append(dict(code='MISSING_SOURCE', fields=[path]))
    return result


def identity(row, issuer=False):
    keys = ('issuer_id', 'full_name', 'short_name') if issuer else ('bond_id', 'code', 'name', 'market')
    result = {}
    for key in keys:
        value = row.get(key)
        if issuer and isinstance(value, dict):
            value = value.get('value')
        result[key] = value if isinstance(value, str) else None
    return result


def project(row, response, include, *, source_ids=None, quote_day=None):
    # 同一次请求使用同一快照的引用索引；索引不写入响应，也不在请求间缓存。
    if source_ids is None:
        source_ids = {source['id'] for source in response['sources']}
    result = {'identity': identity(row)}
    for section, fields in (('master', MASTER_FIELDS), ('valuation', VALUATION_FIELDS)):
        if section in include:
            values = row.get(section) or {}
            result[section] = {key: _fact(values.get(key), f'{section}.{key}', response, source_ids) for key in fields}
    if 'quotes' in include:
        quotes = []
        for quote in row.get('quotes', []):
            if quote.get('side') not in ('bid', 'ofr'):
                continue
            public = string_fields(quote, QUOTE_FIELDS)
            # A clean-price raw value is never a yield fallback.
            if public['quote_type'] not in ('yield', 'clean_price', 'dirty_price', 'spread', 'unknown'):
                public['quote_type'] = 'unknown'
            for key in ('raw_value', 'yield_pct', 'volume'):
                try:
                    number(public[key])
                except InputError:
                    public[key] = None
            if public['quality'] != 'verified' or public['source_ref'] not in source_ids:
                public['yield_pct'] = None
            quotes.append(public)
        result['quotes'] = quotes
        result['best'] = _best(quotes, response, quote_day)
    return result


def _instant(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.utcoffset() is None:
        raise ValueError('报价证据缺少时区')
    return stamp


def _best(quotes, response=None, quote_day=None):
    # 精确快照含当下时刻；仅提供业务日期时，次日上海零点为排他上界。
    end = _instant(response['generated_at']) if response and response.get('generated_at') else datetime.now(timezone.utc)
    as_of = response.get('as_of') if response else None
    if as_of:
        if len(as_of) == 10:
            snapshot_day = iso_date(as_of)
            quote_day = min(quote_day, snapshot_day) if quote_day else snapshot_day
        else:
            end = min(end, _instant(as_of))
    zone = ZoneInfo('Asia/Shanghai')
    groups = {}
    for q in quotes:
        if (q.get('status') != 'active' or q.get('freshness') != 'fresh' or q.get('yield_pct') is None
                or q.get('yield_basis') not in COMPARABLE_YIELD_BASES):
            continue
        try:
            iso_date(q.get('settlement_date'))
        except ValueError:
            continue
        evidence = [q[key] for key in ('source_updated_at','last_confirmed_active_at') if q.get(key)]
        try:
            stamp = max(_instant(value) for value in evidence)
            reason = 'QUOTE_AFTER_CUTOFF' if stamp > end or quote_day and stamp.astimezone(zone).date() > quote_day else None
        except (ValueError, TypeError):
            reason = 'QUOTE_EVIDENCE_TIME_UNKNOWN'
        if reason:
            warning = dict(code=reason, fields=['quotes'])
            if response is not None and warning not in response['warnings']:
                response['warnings'].append(warning)
            continue
        key = (q['yield_basis'], q['settlement_date'])
        group = groups.setdefault(key, dict(yield_basis=key[0], settlement_date=key[1], bid=None, ofr=None))
        current = group[q['side']]
        if current is None or ((Decimal(q['yield_pct']) < Decimal(current['yield_pct'])) if q['side'] == 'bid'
                               else (Decimal(q['yield_pct']) > Decimal(current['yield_pct']))):
            group[q['side']] = q
    values = list(groups.values())
    return dict(bid=values[0]['bid'] if len(values) == 1 else None,
                ofr=values[0]['ofr'] if len(values) == 1 else None, groups=values)


def page_rows(rows, request, snapshot):
    fingerprint = hashlib.sha256(json.dumps({k: v for k, v in request.items() if k != 'cursor'},
                                            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    offset = 0
    if 'cursor' in request:
        try:
            cursor = json.loads(base64.urlsafe_b64decode(request['cursor'].encode()))
            if cursor['snapshot'] != snapshot.snapshot_id or cursor['query'] != fingerprint:
                raise InputError('分页游标快照或条件已变化')
            offset = integer(cursor['offset'], 0, len(rows))
        except (ValueError, KeyError, TypeError, UnicodeError):
            raise InputError('分页游标无效') from None
    end = offset + request.get('limit', 10)
    if end >= len(rows):
        return rows[offset:end], False, None
    next_page = dict(snapshot=snapshot.snapshot_id, query=fingerprint, offset=end)
    return rows[offset:end], True, base64.urlsafe_b64encode(json.dumps(next_page).encode()).decode()


def lookup(name, request, snapshot, response):
    issuer = name == 'issuer_info'
    id_key = 'issuer_id' if issuer else 'bond_id'
    if request['mode'] == 'get':
        rows = snapshot.lookup_issuers(request[id_key]) if issuer else snapshot.lookup_bonds(request[id_key])
        if 'market' in request:
            rows = [r for r in rows if r.get('market') == request['market']]
        if len(rows) != 1:
            response['status'] = 'ambiguous' if rows else 'not_found'
            response['data'] = {'candidates': [identity(r, issuer) for r in rows]}
            return
        if issuer:
            source_ids = {source['id'] for source in response['sources']}
            response['data'] = {'identity': identity(rows[0], True), **{
                key: _fact(rows[0].get(key), f'issuer.{key}', response, source_ids) for key in ISSUER_FIELDS
            }}
        else:
            response['data'] = project(rows[0], response, request.get('include', ['master', 'valuation', 'quotes']))
        if response['missing_fields'] or response['warnings']:
            response['status'] = 'partial'
        return
    query = request['query'].strip().casefold()
    matches = []
    rows = snapshot.search_issuers() if issuer else snapshot.search_bonds()
    for row in rows:
        if request.get('market') and row.get('market') != request['market']:
            continue
        keys = ('issuer_id', 'full_name', 'short_name', 'aliases', 'former_names') if issuer else ('bond_id', 'code', 'name', 'aliases')
        hits = []
        for key in keys:
            value = row.get(key)
            if isinstance(value, dict):
                value = value.get('value')
            values = value if isinstance(value, list) else [value]
            for candidate in values:
                if isinstance(candidate, dict):
                    candidate = candidate.get('name')
                if not isinstance(candidate, str):
                    continue
                normalized = candidate.casefold()
                kind = 'exact' if normalized == query else 'substring' if query in normalized else 'fuzzy' if difflib.SequenceMatcher(None, query, normalized).ratio() >= .7 else None
                if kind:
                    hits.append(dict(field=key, text=candidate, match_kind=kind))
        if hits:
            rank = min(MATCH_ORDER.index(h['match_kind']) for h in hits)
            matches.append({**identity(row, issuer), 'match_kind': MATCH_ORDER[rank], 'matches': hits})
    matches.sort(key=lambda r: (MATCH_ORDER.index(r['match_kind']), r.get('code') or '', r[id_key] or ''))
    # A sole fuzzy/substring candidate remains a suggestion, never confirmation.
    exact = [match for match in matches if match['match_kind'] == 'exact']
    resolved = exact[0][id_key] if len(exact) == 1 else None
    page, more, cursor = page_rows(matches, request, snapshot)
    response['status'] = 'not_found' if not matches else 'ok' if resolved is not None else 'ambiguous'
    response['data'] = dict(candidates=page, total=len(matches), has_more=more, cursor=cursor,
                            **{f'resolved_{id_key}': resolved})
