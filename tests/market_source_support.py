"""Small deterministic books for tests of the paginated market-source contract."""
from contextlib import nullcontext

from server.market import MarketService
from server.market_cache import project_settlement, requested_clearings
from server.market_filters import matches, number
from server.qt_market import order


class FixtureMarketBook:
    def __init__(self, rows):
        self.read = rows

    def public_snapshot(self):
        return nullcontext()

    def query_private(self, *args, **kwargs):
        return [], 0

    def query(self, filters, statuses, *, before=0, before_uni=0, limit=50, codes=None, excluded=(), private_codes=()):
        wanted = set(codes) if codes is not None else None
        excluded = set(excluded)
        private = set(private_codes)
        rows = []
        for source in self.read(filters['channel'], filters['broker']):
            row = project_settlement(source, requested_clearings(filters), api=True)
            code = row.get('code')
            if not code or not row.get('name') or code in excluded or wanted is not None and code not in wanted:
                continue
            if code not in private and all(number(row.get(k)) is None for k in ('ob', 'oo')):
                continue
            projected = MarketService._project([row], statuses, {})
            if projected and matches(projected[0], filters):
                rows.append(row)
        rows.sort(key=order, reverse=True)
        total = len(rows)
        if before:
            rows = [row for row in rows if order(row) < (before, str(before_uni))] if before_uni else [
                row for row in rows if order(row)[0] < before]
        return rows[:limit], total


def public_book(source):
    if source is None:
        return None
    return source if hasattr(source, 'query') else FixtureMarketBook(source)


class FixtureQtBook:
    configured = True

    def __init__(self, book):
        self.book = book

    def __getattr__(self, name):
        return getattr(self.book, name)

    def record_chunks(self, owner, *, codes=None, row_ids=None, excluded=(), grouped=False):
        wanted = None if codes is None else set(codes)
        keys = None if row_ids is None else set(row_ids)
        omitted = set(excluded)
        records = [row for row in self.book.rows(owner)
                   if (wanted is None or row['code'] in wanted)
                   and (keys is None or row['rowId'] in keys) and row['rowId'] not in omitted]
        records.sort(key=order, reverse=True)
        if grouped:
            records.sort(key=lambda row: row['code'])
        yield records

    def page_records(self, owner, *, before=0, before_uni=0, limit=50, **selection):
        records = next(self.record_chunks(owner, **selection))
        total = len(records)
        if before:
            records = [row for row in records if order(row) < (before,str(before_uni))] if before_uni else [
                row for row in records if order(row)[0] < before]
        return records[:limit], total


def qt_book(book):
    return book if book is None or callable(getattr(book,'record_chunks',None)) else FixtureQtBook(book)
