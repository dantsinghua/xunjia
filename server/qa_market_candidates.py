"""Read dated quotes once from the public book and the requesting owner's QT book."""
from datetime import datetime
from itertools import chain, groupby, islice

from .market_filters import maturity_years, number
from .qa_candidate_fallback import fallback_quotes, matches_candidate
from .qa_conditions import BROKER_NAMES, matching_quotes
from .qa_quote_selection import ZONE, clearing_scope

MAX_RECORDS = 100_000


def _today(at, now):
    if at is None or at > now:
        return False
    try:
        return datetime.fromtimestamp(at, ZONE).date() == datetime.fromtimestamp(now, ZONE).date()
    except (ValueError, OverflowError, OSError):
        return False


def _qb_record(raw, now):
    at = number(raw.get('updated_at'))
    if not _today(at, now):
        return None
    clearing = raw.get('clearing')
    label = str(raw.get('channel') or 'QB').removesuffix(' · ' + str(clearing or '清算未知'))
    bid, ofr = number(raw.get('best_bid')), number(raw.get('best_ofr'))
    if bid is None and ofr is None:
        return None
    return {'at': at, 'source': label, 'broker': BROKER_NAMES.get(label, label), 'clearing': clearing,
            'bid': bid, 'ofr': ofr,
            'bid_volume_wan': number(raw.get('best_bid_vol')), 'ofr_volume_wan': number(raw.get('best_ofr_vol'))}


def _qt_records(raw, now):
    stamp = number(raw.get('issueTime'))
    if stamp is None or not _today(stamp / 1000, now) or raw.get('qt_status') != 'ACTIVE':
        return
    broker = raw.get('qt_broker_name') or ''
    for side, field in (('bid', 'ob'), ('ofr', 'oo')):
        reason = raw.get('qt_compare_reasons', {}).get(side, 'UNVERIFIED')
        price = number(raw.get(field))
        if price is not None and reason in (None, '', 'SETTLEMENT_UNCONFIRMED'):
            yield {'at': stamp / 1000, 'source': 'QT', 'broker': BROKER_NAMES.get(broker, broker),
                   'clearing': raw.get('qt_settlement', {}).get(side), side: price,
                   side + '_volume_wan': number(raw.get(field + 'v'))}


def _static_batches(lookup, bonds):
    from .market import parse_filter
    if not callable(lookup):
        return
    codes = iter(bonds)
    while batch := list(islice(codes, 500)):
        items, _ = lookup(parse_filter(None), {}, windcodes=batch, codes=batch, limit=len(batch))
        for item in items:
            row = bonds[item['code']]
            live_tenor = maturity_years(row.get('residual_days'), row.get('term')) is not None
            for field in ('name', 'issuer', 'bondType', 'residual_days', 'term'):
                value = item.get(field)
                if value in (None, ''):
                    continue
                if live_tenor and field in ('term', 'residual_days'):
                    continue
                row[field] = value


def _native_rows(qb, qt_chunks, owner, now):
    if callable(qb):
        for code, aliases in groupby(qb(None), key=lambda pair: pair[0]['windcode']):
            streams = []
            meta = tenor = None
            meta_at = tenor_at = float('-inf')
            for static, raw_quotes in aliases:
                quotes = filter(None, (_qb_record(raw, now) for raw in raw_quotes))
                first = next(quotes, None)
                if first is None:
                    continue
                # The first current yield of this alias is its latest. Never let an
                # empty, stale or unpriced alias displace one with a usable tenor.
                at = first['at']
                if at > meta_at:
                    meta, meta_at = static, at
                if at > tenor_at and maturity_years(static.get('residual_days'), static.get('residual_maturity')) is not None:
                    tenor, tenor_at = static, at
                streams.append(chain((first,), quotes))
            if meta is not None:
                term = tenor if tenor is not None else meta
                yield {'code': code, 'name': meta['sec_name'], 'issuer': meta.get('issuer'),
                       'bondType': meta.get('bond_type'), 'residual_days': term.get('residual_days'),
                       'term': term.get('residual_maturity')}, chain.from_iterable(streams)
    if callable(qt_chunks):
        for chunk in qt_chunks(owner, grouped=True):
            for raw in chunk:
                quotes = list(_qt_records(raw, now))
                if quotes:
                    yield {'code': raw['code'], 'name': raw.get('name') or raw['code'],
                           'term': raw.get('term')}, quotes


def iter_candidate_quotes(market, owner, keyword, conditions, now, *, question='', ranking_keyword=None):
    """Merge complete, matching QB and owner-scoped QT quotes before ranking."""
    from .qa_workflow import WorkflowError
    qb = getattr(getattr(getattr(market, 'public_source', None), 'source', None), 'qa_quote_snapshot', None)
    qt = getattr(market, 'qt_provider', None)
    qt_chunks = getattr(qt, 'record_chunks', None)
    fallback = (not callable(qb) and (not callable(qt_chunks) or getattr(market, 'detail_provider', None))
                or qt is not None and not callable(qt_chunks))

    # Cache canonical metadata even for a rejected bond. QT and QB can publish
    # the same code, and the live residual tenor takes precedence over static data.
    catalog = {}
    eligible = {}
    count = 0
    matching_bonds = 0
    scope_keyword = keyword if ranking_keyword is None else ranking_keyword
    lookup = None if fallback else getattr(market, 'static_lookup', None)
    try:
        stream = (fallback_quotes(market, owner, keyword, conditions, now) if fallback
                  else _native_rows(qb, qt_chunks, owner, now))
        while batch := list(islice(stream, 500)):
            new = {}
            for row, _ in batch:
                code = row['code']
                if code not in catalog:
                    catalog[code] = new[code] = row
            _static_batches(lookup, new)
            for code, row in new.items():
                if matches_candidate(row, keyword, conditions):
                    allowed = clearing_scope(question, row, scope_keyword)
                    eligible[code] = (row, [], allowed)
            for raw_row, quotes in batch:
                entry = eligible.get(raw_row['code'])
                if entry is None:
                    continue
                _, kept, allowed = entry
                for q in matching_quotes(quotes, conditions, allowed):
                    if not kept:
                        matching_bonds += 1
                        if fallback and matching_bonds > 5000:
                            raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
                    count += 1
                    if count > MAX_RECORDS:
                        raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
                    kept.append(q)
    except WorkflowError:
        raise
    except Exception as exc:
        code = 'QA_QUOTE_CAPACITY_EXCEEDED' if str(exc) == 'QA_QUOTE_CAPACITY_EXCEEDED' else 'QA_MARKET_UNAVAILABLE'
        raise WorkflowError(code) from exc
    for row, quotes, _ in eligible.values():
        if quotes:
            yield row, quotes
