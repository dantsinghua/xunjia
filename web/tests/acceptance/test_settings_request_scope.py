"""交错返回时，设置表单与历史分页必须属于当前操作与对手。"""
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect


@pytest.fixture
def settings(browser, frontend_url):
    page = browser.new_page()
    binding = {"workbench_id": "desk", "account_uid": "own", "version": 1}

    def service(route):
        path = urlsplit(route.request.url).path
        if path == "/api/auth/me":
            route.fulfill(json={"ok": True, "data": {
                "user_id": "operator", "display_name": "Operator", "binding": binding, "account_uid": "own"}})
        else:
            route.fulfill(json={"ok": False, "hint": "Unused source"})

    page.route(frontend_url + "/api/**", service)
    page.set_default_timeout(6000)
    page.add_init_script("localStorage.setItem('xj_auth_token','synthetic')")
    try:
        yield page, frontend_url + "/#/link"
    finally:
        page.close()


def settle(page):
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


@pytest.mark.parametrize("old_result", ["success", "failure"])
def test_qt_late_poll_after_save(settings, old_result):
    page, url = settings
    reads, held = [], []
    reload_latest = False
    initial = dict(host="old.example", port=8010, revision="first", qt_account_ids=[], stats={},can_manage=True)
    updated = dict(initial, host="new.example", revision="second")
    latest = dict(updated, host="latest.example", revision="third")

    def quote_source(route):
        if route.request.method == "PUT":
            assert route.request.post_data_json["expected_revision"] == "first"
            route.fulfill(json={"ok": True, "data": updated})
        else:
            reads.append(route.request)
            if len(reads) == 2:
                held.append(route)
            else:
                data = initial if len(reads) == 1 else latest if reload_latest else updated
                route.fulfill(json={"ok": True, "data": data})

    page.route("**/api/im/qt-quote", quote_source)
    page.goto(url)
    page.locator("#settings-nav-qt").click()
    host = page.locator("[name=qt-host]")
    expect(host).to_have_value(initial["host"])
    # 保留定时轮询请求，直到下一次保存成功。
    if not held:
        page.wait_for_event("request", predicate=lambda r: r.url.endswith("/api/im/qt-quote") and r.method == "GET")
    host.fill(updated["host"])
    page.get_by_test_id("qt-save").click()
    expect(page.get_by_test_id("qt-config").get_by_role("status")).to_be_visible()
    with page.expect_response(lambda r: r.request == reads[1]):
        held[0].fulfill(json={"ok": True, "data": initial} if old_result == "success"
                        else {"ok": False, "hint": "superseded read"})
    settle(page)
    expect(host).to_have_value(updated["host"], timeout=1000)
    expect(page.get_by_test_id("qt-config").get_by_role("alert")).to_have_count(0)
    reload_latest = True
    page.get_by_test_id("qt-reload").click()
    expect(host).to_have_value(latest["host"])


@pytest.mark.parametrize("defer_a", [False, True])
def test_history_cursor_and_rows_belong_to_selected_peer(settings, defer_a):
    page, url = settings
    calls, held = [], []

    def history(route):
        query = parse_qs(urlsplit(route.request.url).query)
        peer = query.get("peer", [""])[0]
        before = query.get("before", [None])[0]
        calls.append((peer, before))
        token = 101 if peer == "A" else 202
        native_id = f"{peer or 'all'}-{'older' if before else 'first'}"
        data = {"workbench_id": "desk", "account_uid": "own", "binding_version": 1,
                "items": [{"id": native_id, "native_id": native_id, "occurred_at": 1,
                           "peer_id": peer, "text": native_id, "media": []}],
                "has_more": before is None, "next_cursor": None if before else token}
        if defer_a and peer == "A" and before is not None:
            held.append((route, data))
        else:
            route.fulfill(json={"ok": True, "data": data})

    page.route("**/api/im/history?*", history)
    page.goto(url)
    page.locator("#settings-nav-history").click()
    panel = page.get_by_test_id("native-history")
    peer = panel.get_by_role("textbox")
    refresh = panel.get_by_role("button", name="刷新已入库历史")
    older = panel.get_by_role("button", name="加载更早历史")
    peer.fill("A")
    refresh.click()
    expect(panel.locator("[data-native-id=A-first]")).to_be_visible()
    if defer_a:
        with page.expect_request(lambda r: "before=101" in r.url):
            older.click()
    peer.fill("B")
    if older.is_visible():
        older.click()
    else:
        refresh.click()
    expect(panel.locator("[data-native-id=B-first]")).to_be_visible(timeout=1500)
    older.click()
    expect(panel.locator("[data-native-id=B-older]")).to_be_visible()
    if defer_a:
        delayed, response = held[0]
        with page.expect_response(lambda r: r.request == delayed.request):
            delayed.fulfill(json={"ok": True, "data": response})
        settle(page)
        expect(panel.locator("[data-native-id=A-older]")).to_have_count(0)
    assert calls[-2:] == [("B", None), ("B", "202")]
    expect(panel.locator("[data-native-id=A-first]")).to_have_count(0)
    peer.fill("")
    refresh.click()
    expect(panel.locator("[data-native-id=all-first]")).to_be_visible()
    expect(panel.locator("[data-native-id=B-older]")).to_have_count(0)
