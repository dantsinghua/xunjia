"""390px 下从真实应用入口打开问答历史，用合成只读响应检查可见性、滚动、输入和切换。"""
from datetime import datetime, timezone
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout


SESSIONS = [
    {'id': 'qa-local-a', 'title': '合成历史甲', 'created_at': 1, 'updated_at': 2},
    {'id': 'qa-local-b', 'title': '合成历史乙', 'created_at': 1, 'updated_at': 1},
]


def responses():
    fixtures = {
        '/api/auth/me': {'user_id': 'qa-reader', 'display_name': '合成读者', 'binding': None, 'account_uid': None},
        '/api/qa/workflow': {'configured': True, 'enabled': True},
        '/api/qa/sessions': {'items': SESSIONS, 'has_more': False},
    }
    for session in SESSIONS:
        label = session['title'][-1]
        messages = [
            {'id': f'{label}-{n}', 'role': 'ai', 'state': 'complete', 'request_id': f'local-{n}',
             'text': f'**回答{label}{n:02}**\n\n' + '这是用于独立验证滚动的合成内容。' * 4}
            for n in range(24)
        ]
        fixtures['/api/qa/sessions/' + session['id']] = {'session': session, 'messages': messages}
    return fixtures


def visible_text(marker):
    # 实际文字的每一行都须进入屏幕及祖先的裁剪区，避免零宽容器中有文本也被算成可见。
    return marker.evaluate("""e => {
      const range = document.createRange(); range.selectNodeContents(e);
      let left=0, right=innerWidth, top=0, bottom=innerHeight;
      for (let n=e.parentElement; n; n=n.parentElement) {
        const s=getComputedStyle(n), r=n.getBoundingClientRect();
        if (s.overflowX!=='visible') {left=Math.max(left,r.left); right=Math.min(right,r.right);}
        if (s.overflowY!=='visible') {top=Math.max(top,r.top); bottom=Math.min(bottom,r.bottom);}
      }
      const lines=[...range.getClientRects()];
      return lines.length>0 && lines.every(r=>r.width>0 && r.height>0 && r.left>=left-1
        && r.right<=right+1 && r.top>=top-1 && r.bottom<=bottom+1);
    }""")


def expose(marker):
    marker.wait_for(state='attached')
    marker.evaluate("e => e.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'})")


def scroll_positions(marker):
    return marker.evaluate("""e => {
      const out=[]; for(let n=e.parentElement;n;n=n.parentElement)
        if(n.scrollHeight>n.clientHeight && ['auto','scroll'].includes(getComputedStyle(n).overflowY))
          out.push([n.scrollHeight,n.clientHeight,n.scrollTop]);
      out.push([document.documentElement.scrollHeight,innerHeight,window.scrollY]);return out;
    }""")


def verify_mobile(dist, browser):
    dist = Path(dist).resolve()
    fixtures, writes, seen = responses(), [], []
    checks = {}
    with browser.new_context(viewport={'width': 390, 'height': 844}, locale='zh-CN', timezone_id='UTC',
                             reduced_motion='reduce', device_scale_factor=1, service_workers='block') as context:
        def handle(route):
            parts = urlsplit(route.request.url)
            if parts.netloc != 'qa.invalid':
                return route.abort()
            if parts.path.startswith('/api/'):
                if route.request.method != 'GET':
                    writes.append(route.request.method)
                    return route.fulfill(status=405, json={'ok': False})
                seen.append(parts.path)
                if parts.path in fixtures:
                    return route.fulfill(json={'ok': True, 'data': fixtures[parts.path]})
                return route.fulfill(status=404, json={'ok': False})
            path = dist / (parts.path.removeprefix('/') or 'index.html')
            if path.resolve().is_relative_to(dist) and path.is_file():
                return route.fulfill(path=path, content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream')
            return route.abort()

        context.route('**/*', handle)
        context.add_init_script("localStorage.setItem('xj_auth_token','offline-synthetic-token')")
        page = context.new_page()
        page.set_default_timeout(5000)
        page.clock.set_fixed_time(datetime(2026, 11, 27, 3, tzinfo=timezone.utc))
        page.goto('http://qa.invalid/#/chat', wait_until='domcontentloaded')
        page.add_style_tag(content='*,*::before,*::after{scroll-behavior:auto!important;animation:none!important;transition:none!important}')
        first = page.get_by_text('回答甲00', exact=True)
        last = page.get_by_text('回答甲23', exact=True)
        expose(first)
        checks['viewport'] = page.evaluate('innerWidth===390 && innerHeight===844')
        checks['body_width'] = page.locator('.md-body').first.evaluate('n=>n.getBoundingClientRect().width>0')
        checks['first_answer_visible'] = visible_text(first)
        before = scroll_positions(first)
        if checks['first_answer_visible']:
            rect = first.bounding_box()
            page.mouse.move(rect['x']+rect['width']/2, rect['y']+rect['height']/2)
            page.mouse.wheel(0, 450)
            try:
                page.wait_for_function("""([el,prior])=>{let i=0;for(let n=el.parentElement;n;n=n.parentElement){
                    if(n.scrollHeight>n.clientHeight && ['auto','scroll'].includes(getComputedStyle(n).overflowY)){
                      if(n.scrollTop!==prior[i++][2])return true;}}
                    return window.scrollY!==prior[prior.length-1][2];}""",
                    arg=[first.element_handle(),before], timeout=4000)
            except BrowserTimeout:
                pass  # 下面的滚动位置断言保留失败，继续验证输入和会话切换。
        after = scroll_positions(first)
        checks['scroll_by_wheel'] = any(a[2] != b[2] for a,b in zip(before,after))
        expose(last)
        checks['last_answer_visible'] = visible_text(last)
        checks['body_can_scroll'] = any(span>size for span,size,_ in scroll_positions(last))
        box = page.get_by_role('textbox').last
        try:
            box.fill('合成草稿，留在浏览器')
            checks['editable_input'] = box.input_value() == '合成草稿，留在浏览器' and box.evaluate("e=>e===document.activeElement")
        except BrowserTimeout:
            checks['editable_input'] = False
        checks['input_inside_viewport'] = box.evaluate("e=>{const r=e.getBoundingClientRect();return r.width>0 && r.left>=0 && r.right<=innerWidth+1}")
        other = page.get_by_role('button', name=SESSIONS[1]['title'], exact=True)
        other.click()
        switched = page.get_by_text('回答乙00', exact=True)
        expose(switched)
        checks['switched_visible'] = visible_text(switched) and first.count() == 0
        checks['selected_session'] = other.get_attribute('aria-current') == 'page'
        checks['read_only'] = not writes and all('/api/qa/sessions/' + item['id'] in seen for item in SESSIONS)
    return {'checks': checks}


def test_readable_responses_scroll_composer_and_session_switch_at_390px(browser):
    report = verify_mobile(Path(__file__).resolve().parents[2] / 'dist', browser)
    assert all(report['checks'].values()), [key for key,value in report['checks'].items() if not value]
