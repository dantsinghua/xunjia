"""Real Vue entrypoint against intercepted synthetic APIs; no business server."""
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.sync_api import sync_playwright
import pytest


ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="session")
def frontend_url(tmp_path_factory):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    log = (tmp_path_factory.mktemp("vite") / "server.log").open("w")
    process = subprocess.Popen(
        ["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
        cwd=ROOT / "web", stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("Dedicated Vite server exited; inspect pytest Vite log")
            try:
                with urlopen(url, timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("Dedicated Vite server did not become ready")
        yield url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log.close()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        yield browser
        browser.close()


@pytest.fixture
def ui(browser, frontend_url):
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    context.add_init_script("localStorage.setItem('xj_auth_token', 'synthetic-qa-token')")
    page = context.new_page()
    page.set_default_timeout(10000)
    page.set_default_navigation_timeout(20000)
    requests = []
    counts = Counter()
    state = {"answer": "**真实回答标记**", "bot_error": None, "chat_error": False,
             "auth_status": 200, "qa_status": 200, "bond_detail": {}, "rfq_enabled": False,
             "rfq_status": "queued", "rfq_fail_first": False, "rfq_stale": False,
             "reconciled": False, "reconcile_error": False,
             "qa_sessions": [], "qa_messages": {}, "qa_requests": {}}
    bond = {"code": "000100.IB", "name": "合成债券", "tags": [], "status": "待询价"}

    def route(request_route):
        request = request_route.request
        parsed = urlsplit(request.url)
        if not request.url.startswith(frontend_url + "/"):
            request_route.abort()
            return
        if not parsed.path.startswith("/api/"):
            request_route.continue_()
            return
        requests.append(request)
        counts[parsed.path] += 1
        if parsed.path == "/api/bonds/export" and state.get("export_bytes") is not None:
            request_route.fulfill(status=200, body=state["export_bytes"], headers={
                "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "Content-Disposition": 'attachment; filename="synthetic-export.xlsx"',
            })
            return
        status = 200
        data = {"ok": True, "data": []}
        if parsed.path == "/api/auth/me":
            status = state["auth_status"]
            data["data"] = {"user_id": "qa-trader", "display_name": "验收交易员", "account_uid": "910001", "binding": {"account_uid": "910001"}}
            if status != 200:
                data = {"ok": False, "hint": "合成身份已失效"}
        elif parsed.path == "/api/im/qt-quote":
            data["data"] = {'can_manage':True,"revision":"new","mode":"fix","shared":True,"enabled":False,"configured":False,"mapped":False,
                "host":"","port":0,"username":"","password_set":False,"sender_comp_id":"","target_comp_id":"",
                "transport":"tls","plaintext_confirmed":False,"server_name":"","ca_file":"","client_cert_file":"","client_key_file":"",
                "heartbeat_seconds":60,"connect_timeout_seconds":10,"encoding":"utf-8","sending_timezone":"Asia/Shanghai","timezone":"Asia/Shanghai",
                "qt_account_ids":[],"mapped_account_count":0,"collector_active":False,"collector_state":"stopped","code":"QT_STOPPED","note":"QT未配置",
                "fix_session_connected":False,"stats":{"quotes_received":0,"quotes_written":0,"duplicate_quotes":0,"rejected_quotes":0,"reconnects":0}}
        elif parsed.path == "/api/qa/sessions":
            if request.method == 'POST':
                assert request.post_data_json == {}
                sid = 'synthetic-qa-session-' + str(len(state['qa_sessions']) + 1)
                stamp = time.time()
                session = {'id': sid, 'title': '新会话', 'created_at': stamp, 'updated_at': stamp}
                state['qa_sessions'].insert(0, session)
                state['qa_messages'][sid] = []
                data['data'] = session
            else:
                assert request.method == 'GET'
                data['data'] = {'items': sorted(state['qa_sessions'], key=lambda item: item['updated_at'], reverse=True),
                                'has_more': False, 'next_before': None}
        elif parsed.path.startswith('/api/qa/sessions/'):
            assert request.method == 'GET'
            sid = parsed.path.rsplit('/', 1)[1]
            session = next((item for item in state['qa_sessions'] if item['id'] == sid), None)
            if session is None:
                status, data = 404, {'ok': False, 'hint': '合成会话不存在'}
            else:
                data['data'] = {'session': session, 'messages': state['qa_messages'][sid]}
        elif parsed.path == '/api/qa/workflow':
            data['data'] = {'can_manage':True,'available': True, 'enabled': True, 'configured': True, 'app_key_set': True,
                            'base_url': 'https://synthetic-dify.invalid/v1', 'tool_base_url': frontend_url,
                            'revision': 'synthetic-qa-r1', 'hint': '合成问答接口', 'tool_path': '/api/agent/tools/qa_market/query'}
        elif parsed.path == "/api/qa":
            status = state["qa_status"]
            if status != 200:
                data = {"ok": False, "hint": "合成身份已失效"}
            else:
                body = request.post_data_json
                assert set(body) == {'question', 'session_id', 'request_id'}
                sid, rid = body['session_id'], body['request_id']
                assert isinstance(rid, str) and rid
                session = next((item for item in state['qa_sessions'] if item['id'] == sid), None)
                if session is None:
                    status, data = 404, {'ok': False, 'hint': '合成会话不存在'}
                elif rid in state['qa_requests']:
                    original = state['qa_requests'][rid]
                    assert original['body'] == body, 'Same request identity must keep its original question and session'
                    data['data'] = original['result']
                else:
                    stamp = time.time()
                    result = {'answer': state['answer'], 'session_id': sid}
                    messages = state['qa_messages'][sid]
                    if not messages:
                        session['title'] = body['question'][:30]
                    messages.extend([
                        {'id': rid+'-user', 'role': 'user', 'text': body['question'], 'request_id': rid, 'state': 'complete', 'created_at': stamp},
                        {'id': rid+'-ai', 'role': 'ai', 'text': state['answer'], 'request_id': rid, 'state': 'complete', 'created_at': stamp, 'result': result},
                    ])
                    session['updated_at'] = stamp
                    state['qa_requests'][rid] = {'body': body, 'result': result}
                    data['data'] = result
        elif parsed.path == "/api/strategy":
            if request.method == "POST":
                if state.get("strategy_error"):
                    data = {"ok": False, "hint": "合成策略保存被拒绝"}
                else:
                    state["saved_strategy"] = request.post_data_json
            if data.get("ok"):
                saved = state.get("saved_strategy")
                data["data"] = {"configured": bool(saved), "templates": [{k: v for k, v in saved.items() if k != "system"}] if saved else [],
                                "active_template_id": saved["template_id"] if saved else None, "system": saved.get("system", {}) if saved else {}}
        elif parsed.path == "/api/monitor/summary":
            data["data"] = {"bot": {"status": "正常"}, "stats": []}
        elif parsed.path == "/api/monitor/counterparties":
            data["data"] = state.get("counterparties_data", [{"id": "qa-peer", "name": "合成对手甲", "bonds": [{"code": "000100.IB", "name": "合成债券", "stage": "询价中", "trade_day": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()}]}])
        elif parsed.path == "/api/monitor/chat":
            if state["chat_error"]:
                status, data = 503, {"ok": False, "hint": "合成查询故障"}
            elif "chat_pages" in state:
                cursor = parse_qs(parsed.query).get("cursor", [""])[0]
                data["data"] = state["chat_pages"][cursor]
            else:
                data["data"] = {'messages':[{"id": "msg-1", "role": "peer", "text": "最后成功消息-独立验收", "bond": "000100.IB", "tag": "收到", "time": "10:00:00"}], 'bonds':[], 'hasMore':False, 'nextCursor':None}
        elif parsed.path == "/api/im/commands/unknown":
            data["data"] = [] if state["reconciled"] else [{"cmd_id": "cmd-unknown", "peer_id": "qa-peer", "text": "待核对的唯一合成正文",
                "created_at": 1_800_000_000, "expected_result_hash": "review-hash-original", "conflict": True}]
        elif parsed.path == "/api/im/receipts/cmd-unknown/reconcile":
            if state["reconcile_error"]:
                data = {"ok": False, "hint": "独立核对被拒绝"}
            else:
                state["reconciled"] = True
                data["data"] = {"cmd_id": "cmd-unknown", "status": request.post_data_json["status"], "adjudicated": True}
        elif parsed.path == "/api/bot/toggle":
            status = state["bot_error"] or 503
            data = {"ok": False, "hint": "独立验收-拒绝停止"}
        elif parsed.path == "/api/im/links":
            data["data"] = {"active_id": "", "links": []}
            if state["rfq_enabled"]:
                data["data"] = {"active_id": "qa-link", "links": [{
                    "id": "qa-link", "name": "合成当前号", "mode": "oss", "mode_label": "公网信箱",
                    "account_uid": "910001", "workbench_id": "qa-wb", "active": True,
                    "tested": True, "catalog_stale": state["rfq_stale"], "contacts": [{"uin": "910100", "name": "合成收件人", "remark": ""}],
                    "form": {"oss": {"account_uid": "910001", "workbench_id": "qa-wb"}},
                }]}
        elif parsed.path == "/api/im/contacts":
            data["data"] = {"contacts": [{"uin": "910100", "name": "合成收件人", "remark": ""}],
                            "source": "contacts", "org": {"departments": [], "members": []}}
        elif parsed.path == "/api/im/catalog":
            data["data"] = {"workbenches": []}
        elif parsed.path == "/api/bonds":
            data["data"] = [bond]
            data.update(total=1, hasMore=False, nextBefore=0,source='public')
        elif parsed.path == "/api/bonds/resolve":
            data["data"] = [bond]
        elif parsed.path in ("/api/im/rfq/status", "/api/im/inquiry/floor"):
            data["data"] = {"items": []}
        elif parsed.path == "/api/im/rfq/preview":
            body = request.post_data_json
            authorized = [{**item, "peer_id": peer} for item in body["items"] for peer in item["peer_ids"]]
            data["data"] = {"batch_id": "batch-synthetic-fixed", "version": 7, "status": "DRAFT", "items": authorized,
                            "commands_preview": [{"peer_id": "910100", "text": "SERVER-ONLY-服务端最终首句"}]}
        elif parsed.path == "/api/im/rfq/send":
            if state["rfq_fail_first"] and counts[parsed.path] == 1:
                status, data = 503, {"ok": False, "hint": "合成确认响应丢失"}
            else:
                data["data"] = {"batch_id": "batch-synthetic-fixed", "commands": [{
                    "command_id": "cmd-synthetic-fixed", "peer_id": "910100", "status": state["rfq_status"],
                }]}
        elif parsed.path == "/api/bond/000100.IB":
            data['data'] = {"bond": dict(bond), **state['bond_detail']}
            if parsed.path.rsplit("/", 1)[-1] != data['data']["bond"]["code"]:
                data = {"ok": False, "hint": "Bond not found"}
        elif parsed.path == "/api/bonds/export":
            data = {"ok": False, "hint": "合成导出不可用"}
        request_route.fulfill(status=status, content_type="application/json", body=json.dumps(data, ensure_ascii=False))

    page.route("**/*", route)
    # An intercepted WebSocket is mocked unless connect_to_server is called.
    # Calling the sync close method inside this callback deadlocks Playwright
    # 1.63, so leave an inert local peer instead of forwarding to a server.
    page.route_web_socket("**/*", lambda websocket: None)
    try:
        yield page, frontend_url, state, requests, counts
    finally:
        context.close()
