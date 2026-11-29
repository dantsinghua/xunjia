"""用实际渲染的表头、数据行和滚动容器验证两种行情表，无真实行情连接。"""
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import mimetypes

import pytest


def local_rows(qt):
    rows = []
    for i in range(124):
        uid = f'{200-i:03d}'
        private_only = i >= 122
        rows.append({'code':f'OFF{uid}.IB','name':f'合成券{uid}','bondUniCode':uid,
                     'rowId':'qt-'+uid if qt else None,'flowId':-1 if private_only else 500-i//3,
                     'ob':None if private_only else '2.31','oo':None if private_only else '2.33',
                     'val':'2.3/100','ib':'3.4567' if private_only else None,'ibv':'17' if private_only else None,
                     'has_active_intent':private_only,'status':'待询价','term':'1Y','tags':[],
                     'qt_fields':{'Side':'1'},'qt_status':'ACTIVE'})
    return rows


def geometry(page, qt):
    selector = '.qt-table tbody tr[data-row-id]' if qt else 'table.mkt tr.mkt-row'
    return page.locator('.table-scroll').evaluate("""(scroll,sel)=>{
      const rows=[...scroll.querySelectorAll(sel)], table=rows[0].closest('table');
      const h=rows[0].getBoundingClientRect().height, rect=scroll.getBoundingClientRect();
      const last=rows[rows.length-1].getBoundingClientRect(), top=rect.top+scroll.clientTop;
      const headers=[...table.tHead.querySelectorAll('th')].map(x=>x.getBoundingClientRect().bottom);
      const name=r=>r.querySelector('button,.name')?.textContent?.trim();
      return {client:scroll.clientHeight, offset:scroll.scrollTop, row:h, count:rows.length,
        header:Math.round(Math.max(...headers)-top), first:name(rows[0]),last:name(rows[rows.length-1]),
        blank:Math.max(0,Math.round(Math.min(top+scroll.clientHeight,table.getBoundingClientRect().bottom)-last.bottom))};
    }""", selector)


def probe(dist, channel, browser):
    qt = channel=='qt'
    captured, blocked = [], []
    source = Path(dist).resolve()
    def intercept(route):
        req=route.request;p=urlsplit(req.url)
        if p.netloc!='quotes.invalid':return route.abort()
        if not p.path.startswith('/api/'):
            f=source/(p.path.lstrip('/') or 'index.html')
            if f.resolve().is_relative_to(source) and f.is_file():
                return route.fulfill(path=f,content_type=mimetypes.guess_type(str(f))[0] or 'application/octet-stream')
            return route.abort()
        if req.method=='POST' and p.path=='/api/bonds/resolve':return route.fulfill(json={'ok':True,'data':[]})
        if req.method!='GET':
            blocked.append(req.method);return route.fulfill(status=405,json={'ok':False})
        if p.path=='/api/bonds':
            q=parse_qs(p.query);current=q.get('channel',['best'])[0];items=local_rows(current=='qt')
            offset=int(q.get('before',['0'])[0]);uid=q.get('beforeUni',[''])[0];limit=int(q.get('limit',['50'])[0])
            if current==channel:captured.append((offset,uid))
            token=lambda x:x['rowId'] if current=='qt' else x['bondUniCode']
            subset=[r for r in items if not offset or (r['flowId'],token(r))<(offset,uid)]
            rows=subset[:limit]; end=rows[-1] if rows else {}
            return route.fulfill(json={'ok':True,'data':rows,'total':len(items),'hasMore':len(subset)>len(rows),
                'nextBefore':end.get('flowId',0),'nextUni':token(end) if end else 0,
                'source':'qt_private' if current=='qt' else 'public',
                'qtStatus':{'configured':True,'mapped':True},'qtColumns':[{'key':'Side','tag':'54','label':'方向'}]})
        fixtures={'/api/auth/me':{'user_id':'synthetic-owner','display_name':'合成用户','binding':None,'account_uid':None},
                  '/api/brokers':[],'/api/strategy':{'configured':False,'templates':[]},
                  '/api/im/inquiry/floor':{'items':[]}}
        if p.path in fixtures:return route.fulfill(json={'ok':True,'data':fixtures[p.path]})
        return route.fulfill(status=404,json={'ok':False,'hint':'合成只读环境'})
    with browser.new_context(viewport={'width':1280,'height':620},locale='zh-CN',
                             service_workers='block',reduced_motion='reduce') as ctx:
        ctx.route('**/*',intercept)
        ctx.add_init_script("""localStorage.setItem('xj_auth_token','synthetic');window.SharedWorker=class{constructor(){this.port={start(){},close(){},postMessage(){}}}addEventListener(){}};window.Worker=class{postMessage(){}terminate(){}addEventListener(){}};window.WebSocket=class{close(){}addEventListener(){}};""")
        page=ctx.new_page();page.set_default_timeout(4500);page.goto('http://quotes.invalid/#/quote')
        page.locator('table.mkt .name').first.wait_for()
        if qt:page.get_by_test_id('chan-qt').click()
        selector='.qt-table tbody tr[data-row-id]' if qt else 'table.mkt tr.mkt-row'
        page.locator(selector).first.wait_for()
        page.wait_for_timeout(150)
        short=geometry(page,qt)
        page.set_viewport_size({'width':1280,'height':1500})
        page.wait_for_timeout(350)
        tall=geometry(page,qt)
        page.set_viewport_size({'width':1280,'height':800})
        scroll=page.locator('.table-scroll')
        def settle():
            page.evaluate("new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
        pages=[]
        for _ in range(5):
            scroll.evaluate('e=>e.scrollTop=e.scrollHeight');settle();page.wait_for_timeout(120)
            state=geometry(page,qt);pages.append(state)
            if state['last']=='合成券077':break
        scroll.evaluate('e=>e.scrollTop=e.scrollHeight');settle()
        tail=page.locator(selector).last
        last_name=tail.locator('button,.name').first.inner_text()
        # 清算和公共报价为空的两条记录仍显示该合成用户的内部意向。
        private_value='3.4567' in tail.inner_text()
        expected=local_rows(qt)
        expected_cursors=[(expected[i]['flowId'],expected[i]['rowId'] if qt else expected[i]['bondUniCode']) for i in (49,99)]
        checks={'initial_header':short['row']>0 and short['header']>0,'ordinary_window_filled':short['blank']<=2,
                'enlarged_without_scroll':tall['client']>short['client']+500 and tall['blank']<=2,
                'history_cursors':all(x in captured for x in expected_cursors),
                'tail_reachable':last_name=='合成券077','virtual_dom_bounded':0<pages[-1]['count']<len(expected),
                'private_only_tail':private_value,'no_writes':not blocked}
    return {'checks':checks,'short':short,'tall':tall,
            'tail':pages[-1],'history_requests':[list(x) for x in captured if x[0]]}


@pytest.mark.parametrize('channel',['best','qt'])
def test_real_viewport_coverage_and_cursor(channel, browser):
    result=probe(Path(__file__).resolve().parents[2]/'dist',channel,browser)
    assert all(result['checks'].values()),[k for k,v in result['checks'].items() if not v]
