"""Select each side of a dated yield quote within the user's requested scope."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Asia/Shanghai')
CLEARING = re.compile(r'(?:T\s*)?[+＋]\s*(\d+|N)(?![0-9A-Za-z.])', re.I)
# Keep alternatives such as "+0、+1" in the same bond clause.
SEPARATOR = re.compile(r'(?:[,，;；。？?、\n]|以及|同时|和)(?!\s*(?:T\s*)?[+＋])', re.I)


def requested_clearings(question, aliases, *, keyword=None, other_names=()):
    clauses = SEPARATOR.split(question)
    scope = set()
    for clause in clauses:
        speeds = {'+' + n.upper() for n in CLEARING.findall(clause)}
        if not speeds:
            continue
        # "国开" in a model search can match both 26国开05 and 23国开10.
        # Only bind a named bond's filter to that bond. A standalone category
        # such as "国开 +0" can still scope a broad query.
        names_bond = any(alias and re.search(r'(?<![0-9A-Za-z])' + re.escape(alias) + r'(?![0-9A-Za-z])',
                                             clause, re.I) for alias in aliases)
        if keyword and not names_bond and not any(name and name.casefold() in clause.casefold() for name in other_names):
            names_bond = bool(re.search(r'(?<![0-9A-Za-z])' + re.escape(keyword) + r'(?![0-9A-Za-z])', clause, re.I))
        common = re.search(r'(?:均|都|统一|全部|两只券|两券)(?:按|查|看|只要|只看|要|为|清算|交割|的|\s)*(?:T\s*)?[+＋]', clause, re.I)
        # A separate instruction such as "清算速度为 T+1" applies to the query.
        instruction = re.fullmatch(r'(?:只看|只要|按|清算速度|清算|交割|为|的|报价|最新|最优|[\s、/或和及与，,])*',
                                   CLEARING.sub('', clause))
        if names_bond or common or instruction:
            scope.update(speeds)
    return scope or None


def clearing_scope(question, row, keyword):
    if not keyword:
        return {'+' + speed.upper() for speed in CLEARING.findall(question)} or None
    code = str(row['code'])
    return requested_clearings(question, (str(row['name']), code, code.split('.')[0]), keyword=keyword)


def select_quotes(row, quotes, action, allowed=None):
    result = {'code': str(row['code']), 'name': str(row['name']), 'current_day': False,
              'source_at': None, 'clearing': None}
    quoted_clearings = set()
    timestamps = []
    for side in ('bid', 'ofr'):
        eligible = [q for q in quotes if q.get(side) is not None
                    and (allowed is None or q.get('clearing') in allowed)]
        if action == 'latest':
            winner = max(eligible, key=lambda q: q['at'], default=None)
        else:
            winner = min(eligible, key=lambda q: (q[side] if side == 'bid' else -q[side], -q['at']), default=None)
        result[side] = winner[side] if winner else None
        result[side + '_source'] = winner['source'] if winner else ''
        result[side + '_volume_wan'] = winner.get(side + '_volume_wan') if winner else None
        result[side + '_at'] = datetime.fromtimestamp(winner['at'], ZONE).isoformat() if winner else None
        clearing = winner.get('clearing') if winner else None
        result[side + '_clearing'] = clearing if isinstance(clearing, str) and re.fullmatch(r'\+(?:[0-9]+|N)', clearing) else None
        if winner:
            quoted_clearings.add(result[side + '_clearing'])
            timestamps.append(winner['at'])
    if timestamps:
        result['current_day'] = True
        result['source_at'] = datetime.fromtimestamp(max(timestamps), ZONE).isoformat()
    if len(quoted_clearings) == 1:
        result['clearing'] = quoted_clearings.pop()
    return result
