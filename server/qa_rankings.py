"""Keep the first twenty bonds in each requested direction's market ranking."""
from bisect import bisect_right

from .qa_conditions import matching_quotes
from .qa_quote_selection import clearing_scope, select_quotes


def ranked_groups(records, question, keyword, conditions, action):
    limit = 20
    boards = {side: [] for side in conditions.sides}
    counts = dict.fromkeys(conditions.sides, 0)
    for row, quotes in records:
        code = str(row['code'])
        allowed = clearing_scope(question, row, keyword)
        eligible = list(matching_quotes(quotes, conditions, allowed))
        best = select_quotes(row, eligible, 'best')
        shown = select_quotes(row, eligible, 'latest') if action == 'latest' else best
        for side, board in boards.items():
            price = best[side]
            if price is None:
                continue
            counts[side] += 1
            key = (price if side == 'ofr' else -price, code)
            pos = bisect_right(board, key, key=lambda entry: entry[0])
            if pos >= limit:
                continue
            candidate = {k: shown[k] for k in ('name', 'code', 'current_day')}
            candidate.update({k: v for k, v in shown.items() if k == side or k.startswith(side + '_')})
            candidate.update(clearing=shown[side + '_clearing'], source_at=shown[side + '_at'], ranking_yield=price)
            board.insert(pos, (key, candidate))
            if len(board) > limit:
                board.pop()
    return [{'query': ' · '.join(filter(None, (keyword, conditions.label()))) or '当日行情',
             'ranking_side': side, 'total': counts[side], 'truncated': counts[side] > limit,
             'candidates': [item for _, item in board]} for side, board in boards.items()]
