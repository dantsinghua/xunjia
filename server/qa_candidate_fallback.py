"""Market adapters without a native book snapshot use the regular paged read API."""
from .market_filters import maturity_years
from .qa_conditions import TYPE_NAMES


def matches_candidate(row, keyword, conditions):
    if keyword and not any(keyword.casefold() in str(row.get(k) or '').casefold() for k in ('code', 'name', 'issuer')):
        return False
    if conditions.bond_types:
        value = row.get('bondType') or row.get('bond_type') or ''
        if TYPE_NAMES.get(value, value) not in conditions.bond_types:
            return False
    if conditions.min_years is not None:
        years = maturity_years(row.get('residual_days'), row.get('term'))
        if years is None or not conditions.min_years <= years < conditions.max_years:
            return False
    return True


def fallback_quotes(market, owner, keyword, conditions, now):
    from .qa_workflow import QAWorkflow, WorkflowError
    loader = QAWorkflow(market)
    cursor = {}
    seen_cursors = set()
    while True:
        try:
            page = market.page(owner, filter_spec={'keyword': keyword, 'channel': 'best'}, limit=500, **cursor)
        except Exception as exc:
            raise WorkflowError('QA_MARKET_UNAVAILABLE') from exc
        rows = page['data']
        for row in rows:
            if matches_candidate(row, keyword, conditions):
                yield row, loader._quotes(owner, row['code'], now)
        if not page.get('hasMore'):
            return
        if not rows:
            raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
        last = rows[-1]
        position = (last.get('flowId'), last.get('pageKey') or last.get('bondUniCode') or last.get('code'))
        if not position[0] or position in seen_cursors:
            raise WorkflowError('QA_QUOTE_CAPACITY_EXCEEDED')
        seen_cursors.add(position)
        cursor = {'before': position[0], 'before_uni': position[1]}
