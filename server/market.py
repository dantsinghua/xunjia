"""Public quotes with owner-specific overlays; one filter for page/select/export.

The provider must return public rows only. No private intent from the legacy
shared quote cache is trusted. Unconfigured providers return an explicit empty
source, never synthetic prices.
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from copy import deepcopy

from .domain import decimal

# 继续从 server.market 导出既有筛选接口，页面、导出及调用方使用同一套规则。
from .market_filters import CHIPS, PRICES, matches, maturity_years, number, validate_filter
from .market_groups import BID_FIELDS, OFFER_FIELDS


# 容量诊断通过 server.market.json 观察每次解码；已解析的筛选对象应直接进入校验。
def parse_filter(value):
    if value is None or value == '':
        value = {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            raise ValueError('筛选条件须为JSON对象') from None
    return validate_filter(value)


def has_private_value(floor):
    """Only persisted owner instructions or a valid saved floor need a carrier."""
    if not isinstance(floor,dict):return False
    for item in floor.get('instructions') or []:
        if (isinstance(item,dict) and item.get('our_side') in ('BUY','SELL')
                and (number(item.get('target_volume')) or 0) > 0):
            return True
    if floor.get('kind') not in ('bp','yield'):return False
    try:decimal(floor.get('value'))
    except ValueError:return False
    return True


def project_intent(row, floor):
    """Owner group targets/limits, falling back to saved floors without a group."""
    row.update(ib=None, io=None, ibv=None, iov=None)
    row.update(has_active_intent=False, intent_conflicts=[], instructions=[])
    row.pop('floor', None)
    if not isinstance(floor, dict):return
    row['floor'] = deepcopy(floor)
    instructions=floor.get('instructions') or []
    if instructions:
        from .negotiation.prices import number as policy_number
        row['instructions']=deepcopy(instructions)
        row['has_active_intent']=True
        for side,price,volume in (('BUY','ib','ibv'),('SELL','io','iov')):
            own=[item for item in instructions if item.get('our_side')==side]
            if len(own)>1:
                row['intent_conflicts'].append(side)
                continue
            if not own:continue
            instruction=own[0]
            try:
                amount=policy_number(instruction.get('target_volume'))
                if amount>0:row[volume]=format(amount,'f')
            except ValueError:pass
            boundary=instruction.get('boundary') or {}
            if boundary.get('kind')=='YIELD':
                try:row[price]=format(policy_number(boundary.get('value')),'f')
                except ValueError:pass
        return
    try:
        value = decimal(floor.get('value'))
        if floor.get('kind') == 'yield':
            row['ib'] = row['io'] = format(value, 'f')
        elif floor.get('kind') == 'bp':
            valuation = decimal(row.get('val_yield'))
            row['ib'] = format(valuation + value / 100, 'f')
            row['io'] = format(valuation - value / 100, 'f')
    except ValueError:
        pass


class MarketService:
    def __init__(self,repository,*,rows_provider=None,static_provider=None,detail_provider=None,brokers_provider=None,qt_provider=None,static_lookup=None):
        self.repo=repository
        self.rows_provider=rows_provider
        self.static_provider=static_provider
        self.detail_provider=detail_provider
        self.brokers_provider=brokers_provider
        self.qt_provider=qt_provider
        # Keep bounded static lookup independent of live row availability.
        self.static_lookup=static_lookup or getattr(getattr(rows_provider,'__self__',None),'query_private',None)

    MAX_SELECTION = 100000

    def _overlays(self,owner):
        return self.repo.market_overlays(owner)

    @staticmethod
    def _project(sources,status,floors):
        # Construct a whitelist projection: source extras cannot leak intent.
        keys=('code','name','bondUniCode','flowId','issueTime',*BID_FIELDS,*OFFER_FIELDS,'val_yield','net_price',
              'dur','coupon','valDate','bondType','bondRating','issuerRating','implied','issuer','industry','prov','nature',
              'term','residual_days','tags','firmness','clearing')
        result=[]
        for source in sources:
            row={k:deepcopy(source.get(k)) if source.get(k) is None or isinstance(source.get(k),(str,int,float,bool)) or k=='tags' and isinstance(source.get(k),list) and all(isinstance(t,str) for t in source[k]) else None for k in keys}
            from .market_cache import settlement_quotes
            row['settlement_quotes']=settlement_quotes(source.get('settlement_quotes'))
            if not row['code'] or not row['name']:continue
            row.update(status=status.get(row['code'],'待询价'),ib=None,io=None,ibv=None,iov=None,scheme=None)
            vy,np=row['val_yield'],row['net_price']
            row['val']=f'{vy}/{np}' if vy is not None and np is not None else str(vy) if vy is not None else None
            project_intent(row, floors.get(row['code']))
            result.append(row)
        return result

    def _public_query(self,owner,f,*,before=0,before_uni=0,limit=50,codes=None,excluded=(),overlays=None):
        if f['channel'] in ('qt','mm'):return [],0
        status,floors=self._overlays(owner) if overlays is None else overlays
        private_codes={code for code,floor in floors.items() if has_private_value(floor)}
        if len(private_codes)>100000:raise ValueError('本人内部意向候选超过10万条，请缩小范围')
        if self.rows_provider is None:
            if not private_codes or not callable(self.static_lookup):return [],0
            sources,total=self.static_lookup(f,status,windcodes=private_codes,before=before,
                before_uni=before_uni,limit=limit,codes=codes,excluded=excluded)
            return self._project(sources,status,floors),total
        provider=getattr(self.rows_provider,'__self__',None)
        query=getattr(provider,'query',None)
        if callable(query):
            extra={'private_codes':private_codes} if private_codes and callable(getattr(provider,'query_private',None)) else {}
            sources,total=query(f,status,before=before,before_uni=before_uni,limit=limit,codes=codes,excluded=excluded,**extra)
            return self._project(sources,status,floors),total
        # Explicitly injected iterable providers support small offline fixtures.
        # The production QB bound provider always takes the query path above.
        from .market_cache import project_settlement, requested_clearings
        rows=self._project([project_settlement(row,requested_clearings(f),api=True)
                            for row in self.rows_provider(f['channel'],f['broker'])],status,floors)
        members={r['code'] for r in rows}
        wanted=set(codes) if codes is not None else None
        omitted=set(excluded)
        rows=[r for r in rows if (any(number(r.get(k)) is not None for k in ('ob','oo')) or has_private_value(r.get('floor')))
              and matches(r,f) and (wanted is None or r['code'] in wanted) and r['code'] not in omitted]
        rows.sort(key=lambda r:(r.get('flowId') or 0,str(r['bondUniCode'] or '')),reverse=True)
        total=len(rows)
        if before:
            rows=[r for r in rows if (r.get('flowId') or 0)<before or ((r.get('flowId') or 0)==before and before_uni and str(r['bondUniCode'])<str(before_uni))]
        if private_codes and callable(self.static_lookup):
            from .qt_market import page
            sources,extra=self.static_lookup(f,status,windcodes=private_codes-members,before=before,
                before_uni=before_uni,limit=limit,codes=codes,excluded=excluded)
            private=self._project(sources,status,floors)
            return page(rows[:limit]+private,before,before_uni,limit),total+extra
        return rows[:limit],total

    def _query(self,owner,f,*,before=0,before_uni=0,limit=50,codes=None,excluded=(),row_ids=None):
        from .qt_market import combined, details
        query=dict(before=before,before_uni=before_uni,limit=limit,codes=codes,excluded=excluded)
        if f['channel']=='qt' or f['channel']=='best' and self.qt_provider is not None:
            # 同一请求冻结本人意向和公共行情；私有报价由报价簿在独立读事务中取页。
            overlays=self._overlays(owner)
            provider=getattr(self.rows_provider,'__self__',None)
            snapshot=getattr(provider,'public_snapshot',None)
            with snapshot() if callable(snapshot) else nullcontext():
                if f['channel']=='qt':return details(self,owner,f,**query,row_ids=row_ids,overlays=overlays)
                return combined(self,owner,f,**query,overlays=overlays)
        return self._public_query(owner,f,**query)

    def rows(self,owner,f):
        rows,total=self._query(owner,f,limit=self.MAX_SELECTION+1)
        if total>self.MAX_SELECTION:raise ValueError('选择或导出超过10万行，请缩小范围')
        return rows

    def projection_mode(self, owner, selection):
        f = parse_filter(selection.get('filter') or {'groups':selection.get('groups') or ['bond-all']})
        status = self.qt_provider.status(owner) if self.qt_provider is not None else {'configured':False}
        return {'privateCombined': f['channel'] == 'best' and self.qt_provider is not None
                and bool(getattr(self.qt_provider, 'configured', True)),
                'quoteConfigRevision': str(status.get('revision', ''))}

    def resolve_page(self, owner, selection):
        before = self.projection_mode(owner, selection)
        rows = self.resolve(owner, selection)
        after = self.projection_mode(owner, selection)
        if before != after:raise ValueError('行情配置已变化，请重新读取')
        return {'ok':True, 'data':rows, 'total':len(rows), **after}

    def detail(self, owner, code):
        rows = self.resolve(owner, {'windcodes': [code]})
        if not rows:return None
        source = self.detail_provider(code) if self.detail_provider else None
        source = source if isinstance(source, dict) else {}
        # Detail adapters supply market history only. They cannot replace the
        # authenticated bond overlay with a shared-cache intent or another owner.
        return {'bond': rows[0], 'instructions': deepcopy(rows[0].get('instructions',[])),
                **{key: source[key] for key in ('quotes', 'trades', 'intra', 'hist', 'trades_total_today') if key in source}}

    def page(self,owner,*,filter_spec=None,before=0,before_uni=0,limit=50):
        f=parse_filter(filter_spec)
        mode=self.projection_mode(owner, {'filter': f})
        if type(limit) is not int or not 1<=limit<=500:raise ValueError('每页须1至500行')
        rows,total=self._query(owner,f,before=before,before_uni=before_uni,limit=limit+1)
        if mode!=self.projection_mode(owner, {'filter': f}):raise ValueError('行情配置已变化，请重新读取')
        picked=rows[:limit]
        from .qt_quotes import COLUMNS
        qt=f['channel']=='qt'
        reason=None
        if qt and self.qt_provider is None:reason='QT报价接入尚未配置；不显示模拟数据'
        elif qt and not getattr(self.qt_provider,'configured',True):reason='QT配置无效，私有报价未启用；公共行情不受影响'
        elif qt and not self.qt_provider.status(owner).get('mapped',True):reason='当前用户尚未配置本方QT号映射；未展示其他用户数据'
        elif f['channel']=='mm':reason='做市商报价尚未接入'
        elif not qt and self.rows_provider is None and (self.qt_provider is None or not getattr(self.qt_provider,'configured',True)):reason='行情数据源尚未配置'
        source=('qt_private' if qt else 'public_with_private_qt' if f['channel']=='best' and self.qt_provider is not None and getattr(self.qt_provider,'configured',True)
                else 'public' if self.rows_provider else 'not_configured')
        private_only=bool(picked) and all(row.get('flowId')==-1 for row in picked)
        if private_only:
            source='private_intent'
        return {'ok':True,'data':picked,'total':total,'hasMore':len(rows)>limit,
                'nextBefore':picked[-1]['flowId'] if picked else 0,
                'nextUni':(picked[-1].get('pageKey') or picked[-1].get('bondUniCode') or picked[-1]['code']) if picked else 0,
                'limit':limit,'emptyReason':None if picked else reason,'source':source,'groups':f['groups'],
                'qtColumns':COLUMNS if qt else [],**mode,
                'qtStatus':self.qt_provider.status(owner) if self.qt_provider is not None else {'configured':False},
                'sourceNotice':('内部意向按本人保存值展示；外部未提供的报价留空。'
                    if private_only else 'QT意向：本人对话报价明细；底价来自本人已保存策略，不是QT报价。'
                    if qt else '最优报价按同券、到期收益率及可比清算口径合并；QT不参与公共广播。'
                    if source=='public_with_private_qt' else '')}


    def resolve(self,owner,selection):
        if not isinstance(selection,dict):raise ValueError('选择条件无效')
        f=parse_filter(selection.get('filter') or {'groups':selection.get('groups') or ['bond-all']})
        excluded=selection.get('except',[])
        if not isinstance(excluded,list) or len(excluded)>self.MAX_SELECTION or any(not isinstance(x,str) for x in excluded):raise ValueError('排除列表无效')
        row_ids=selection.get('rowIds')
        if row_ids is not None:
            if f['channel']!='qt' or not isinstance(row_ids,list) or len(row_ids)>500 or any(not isinstance(x,str) or not x.startswith('qt-') or len(x)>80 for x in row_ids):
                raise ValueError('QT明细选择无效')
            if not row_ids:return []
            rows,_=self._query(owner,f,row_ids=row_ids,limit=len(row_ids))
            return rows
        if selection.get('selectAll') is True:
            rows,total=self._query(owner,f,excluded=excluded,limit=self.MAX_SELECTION+1)
            if total>self.MAX_SELECTION:raise ValueError('选择或导出超过10万行，请缩小范围')
            return rows
        codes=selection.get('windcodes',[])
        if not isinstance(codes,list) or len(codes)>500 or any(not isinstance(x,str) for x in codes):raise ValueError('券列表无效')
        if not codes:return []
        rows,total=self._query(owner,f,codes=list(dict.fromkeys(codes)),limit=self.MAX_SELECTION+1)
        if total>self.MAX_SELECTION:raise ValueError('券代码对应行情记录超过上限')
        return rows
