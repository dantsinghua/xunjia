"""Retired subscription-group SQL, kept only for the legacy test reader of quote_latest."""
from server.market_filters import CLEARINGS, GROUP_FIELDS, TENOR_YEARS
from server.market_groups import TENOR_BUCKETS


def group_predicate(group):
    """One group as SQL over l = quote_latest, s = bond_static; an unknown group returns None."""
    if group == 'bond-all':
        return '1=1', []
    dim, separator, value = group.partition('_')
    if not separator:
        return None
    if dim in GROUP_FIELDS:
        return GROUP_FIELDS[dim][1] + ' = ?', [value]
    if dim == 'bond-clearing':
        clear = CLEARINGS.get(value)
        return ('l.clearing = ?', [clear]) if clear is not None else ('0', [])
    if dim == 'bond-tenor' and value in TENOR_YEARS:
        lo, hi = TENOR_BUCKETS[value]
        bounds = [(op, n) for op, n in (('>=', lo), ('<', hi)) if n is not None]
        return '(' + ' AND '.join('COALESCE(s.residual_days,0) ' + op + ' ?' for op, _ in bounds) + ')', [n for _, n in bounds]
    return None


def groups_where(groups):
    """Same dimension OR, across dimensions AND; only unknown groups match nothing."""
    dimensions = {}
    all_bonds = False
    for group in groups:
        if group == 'bond-all':
            all_bonds = True
            continue
        predicate = group_predicate(group)
        if predicate is not None:
            dimensions.setdefault(group.partition('_')[0], []).append(predicate)
    if not dimensions:
        return ('1=1', []) if all_bonds else ('0', [])
    sql = ' AND '.join('(' + ' OR '.join(clause for clause, _ in clauses) + ')' for clauses in dimensions.values())
    return sql, [v for clauses in dimensions.values() for _, values in clauses for v in values]
