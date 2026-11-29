"""Request-local QT projection and cross-source bests. No private public-cache writes."""
from collections import Counter
from copy import deepcopy
from heapq import nlargest
from itertools import chain, groupby, islice
from decimal import Decimal, InvalidOperation

from .market_filters import group_clearings
from .market_groups import BID_FIELDS, OFFER_FIELDS


def order(row):
    return (row.get('flowId') or 0,str(row.get('pageKey') or row.get('bondUniCode') or row.get('code') or ''))


def page(rows, before, before_uni, limit):
    rows=sorted(rows,key=order,reverse=True)
    if before:
        rows=[r for r in rows if order(r)<(before,str(before_uni))] if before_uni else [r for r in rows if order(r)[0]<before]
    return rows[:limit]


def numeric(value):
    if value is None or isinstance(value,bool):return None
    try:result=Decimal(str(value))
    except (ValueError,InvalidOperation):return None
    return result if result.is_finite() else None


def enriched(service,owner,records,overlays=None):
    from .market import parse_filter, project_intent
    status,floors=service._overlays(owner) if overlays is None else overlays
    codes=list(dict.fromkeys(row['code'] for row in records));public={}
    # Read only bonds that have QT records. The public book is never fully scanned.
    for start in range(0,len(codes),500):
        batch=codes[start:start+500]
        rows,_=service._public_query(owner,parse_filter(None),codes=batch,limit=501,overlays=(status,floors))
        public.update({row['code']:row for row in rows})
        missing=[code for code in batch if code not in public]
        if missing and callable(service.static_lookup):
            # Empty public placeholders are not quotes, but their registered
            # bond identity and labelled valuation still enrich this user's QT.
            sources,_=service.static_lookup(parse_filter(None),status,windcodes=missing,codes=missing,limit=501)
            public.update({row['code']:row for row in service._project(sources,status,floors)})
    result=[]
    for source in records:
        row={**deepcopy(public.get(source['code'],{})),**deepcopy(source)}
        # QT 经济字段留在原报价；只为缺失的静态资料回填同券公共字段。
        reference = public.get(source['code'], {})
        for key in ('bondUniCode','bondRating','issuerRating','term','tags'):
            if row.get(key) in (None,'',[]):
                row[key] = deepcopy(reference.get(key)) if reference.get(key) is not None else row.get(key)
        row['status']=status.get(row['code'],'待询价');row['scheme']=None
        row['pageKey']=row['rowId']
        # The four leading columns retain the user's PRIVATE floor semantics.
        # BidPx / OfferPx are counterpart prices, never internal limits.
        project_intent(row, floors.get(row['code']))
        clears=set(x for x in row['qt_settlement'].values() if x)
        row['clearing']=next(iter(clears)) if len(clears)==1 else None
        result.append(row)
    return result,public


def _chunks(provider,owner,*,codes=None,row_ids=None,excluded=(),grouped=False):
    if callable(getattr(provider,'record_chunks',None)):
        yield from provider.record_chunks(owner,codes=codes,row_ids=row_ids,excluded=excluded,grouped=grouped)
        return
    # Existing small adapter implementations expose just rows(owner).
    selected=set(codes) if codes is not None else None
    ids=set(row_ids) if row_ids is not None else None
    omitted=set(excluded)
    rows=[r for r in provider.rows(owner) if (selected is None or r['code'] in selected)
          and (ids is None or r['rowId'] in ids) and r['rowId'] not in omitted]
    rows.sort(key=order,reverse=True)
    if grouped:rows.sort(key=lambda row:row['code'])
    yield rows


def _before(row,before,before_uni):
    if not before:return True
    return order(row)<(before,str(before_uni)) if before_uni else order(row)[0]<before


def details(service,owner,f,*,before=0,before_uni=0,limit=50,codes=None,row_ids=None,excluded=(),overlays=None):
    from .market import matches
    provider=service.qt_provider
    if provider is None:return [],0
    simple=(not f['keyword'].strip() and not any(f['chips'].values()) and not f['prices']
            and all(group=='bond-all' for group in f['groups']))
    if simple and callable(getattr(provider,'page_records',None)):
        records,total=provider.page_records(owner,codes=codes,row_ids=row_ids,excluded=excluded,before=before,
            before_uni=before_uni,limit=limit)
        return enriched(service,owner,records,overlays)[0],total
    picked=[];total=0
    for records in _chunks(provider,owner,codes=codes,row_ids=row_ids,excluded=excluded):
        for row in enriched(service,owner,records,overlays)[0]:
            if matches(row,f):
                total+=1
                if len(picked)<limit and _before(row,before,before_uni):picked.append(row)
    return picked,total


def _summaries(records):
    # 对每券每侧只保留各清算档的最佳报价。历史行仍贡献排序水位及排除原因。
    for code,quotes in groupby(records,key=lambda row:row['code']):
        winners={};rejected=Counter();settlements=Counter();clearings={}
        first=None;latest=0
        for row in quotes:
            if first is None:first=row
            latest=max(latest,row['flowId'])
            for side,key in (('bid','ob'),('ofr','oo')):
                reason=row['qt_compare_reasons'][side]
                if reason:
                    rejected[reason]+=row.get('_occurrences',1)
                    continue
                clear=row['qt_settlement'][side]
                settlements[clear]+=1
                clearings[clear]=None
                value=numeric(row.get(key))
                if value is None:continue
                previous=winners.get((side,clear))
                if previous is None or (value<previous[0] if side=='bid' else value>previous[0]):
                    winners[side,clear]=(value,row)
        yield code,first,latest,winners,rejected,settlements,clearings


def _combine(first,public,summary,f):
    from .market import CHIPS,has_private_value
    from .market_cache import project_settlement
    code,_,latest,winners,rejected,settlements,clearings=summary
    if public:
        base=deepcopy(public)
    else:
        base={k:deepcopy(v) for k,v in first.items() if not k.startswith('qt_') and k not in ('rowId','pageKey','_occurrences')}
        base.update(dict.fromkeys((*BID_FIELDS,*OFFER_FIELDS)))
    base['rowId']=code;base['pageKey']=base.get('bondUniCode') or code
    base['flowId']=max(base.get('flowId') or 0,latest)
    public=public or {}
    clear=public.get('clearing') if any(numeric(public.get(k)) is not None for k in ('ob','oo')) else None
    group_clears=group_clearings(f['groups'])
    if f['chips'].get('清算'):clear=CHIPS['清算'][f['chips']['清算']]
    if group_clears and clear not in group_clears:
        clear=next((c for c in group_clears if c in public.get('settlement_quotes',{})),None)
    if clear not in CHIPS['清算'][1:]:
        clear=next((c for c in clearings if c in CHIPS['清算'][1:] and (not group_clears or c in group_clears)),None)
    base=project_settlement(base,[clear] if clear else [],api=True)
    public_clearing=base.get('clearing') if public else None
    base['clearing']=clear
    mismatch=sum(settlements.values())-(settlements[clear] if clear else 0)
    if mismatch:rejected['SETTLEMENT_NOT_COMPARABLE']+=mismatch
    for side,(price,volume,source) in (('bid',BID_FIELDS),('ofr',OFFER_FIELDS)):
        best=numeric(base.get(price))
        if not clear or public_clearing!=clear or best is None:
            base[price]=base[volume]=base[source]=best=None
        win=winners.get((side,clear)) if clear else None
        if win and (best is None or (win[0]<best if side=='bid' else win[0]>best)):
            row=win[1];base[price]=row[price];base[volume]=row[volume];base[source]='QT'
            base['issueTime']=max(base.get('issueTime') or 0,row.get('issueTime') or 0)
            base['winning_'+side]={'source':'QT','row_id':row['rowId'],'quote_time':row['issueTime'],
                                   'settlement':clear,'price_kind':'MATURITY_YIELD'}
    base['qt_excluded']=dict(rejected)
    if any(numeric(base.get(k)) is not None for k in ('ob','oo')) or (public and has_private_value(base.get('floor'))):
        return base
    return None


def combined(service,owner,f,*,before=0,before_uni=0,limit=50,codes=None,excluded=(),overlays=None):
    from .market import matches
    chunks=_chunks(service.qt_provider,owner,codes=codes,grouped=True)
    summaries=_summaries(chain.from_iterable(chunks))
    touched=set(excluded)
    total=0
    def filtered():
        nonlocal total
        while batch:=list(islice(summaries,256)):
            rows,public=enriched(service,owner,[s[1] for s in batch],overlays)
            for summary,first in zip(batch,rows):
                code=summary[0]
                if code in touched:continue
                touched.add(code)
                row=_combine(first,public.get(code),summary,f)
                if row is not None and matches(row,f):
                    total+=1
                    if _before(row,before,before_uni):yield row
    picked=nlargest(limit,filtered(),key=order)
    other,count=service._public_query(owner,f,before=before,before_uni=before_uni,limit=limit,
                                      codes=codes,excluded=tuple(touched),overlays=overlays)
    return page(other+picked,before,before_uni,limit),total+count
