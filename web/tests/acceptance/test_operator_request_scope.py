"""Browser regressions for operator actions pinned to their original recipient, units and selection."""
from time import time
from urllib.parse import urlsplit, parse_qs

import pytest
from playwright.sync_api import expect


ACCOUNT = {"account_uid": "slot-A", "workbench_id": "desk", "version": 1, "context_id": "epoch-A"}
PEERS = [{"id": key, "name": key} for key in ("Peer-A", "Peer-B")]


def setup_ui(ui):
    page, url, *_ = ui
    page.add_init_script("""
        localStorage.setItem('xj_auth_token', 'scope-regression');
        const fetchOriginal = window.fetch.bind(window);
        window.fetch = async (...args) => {
            const path = new URL(args[0], location.href).pathname;
            if (window.holdNext !== path) return fetchOriginal(...args);
            window.holdNext = null;
            const value = await fetchOriginal(...args);
            return new Promise(done => window.releaseHeld = () => {
                window.releaseHeld = null;
                done(window.holdAsFailure ? Promise.reject(new Error('Synthetic delayed failure')) : value);
            });
        };
    """)
    page.route("**/api/auth/me", lambda r: r.fulfill(json={"ok": True, "data": {
        "user_id": "scope-user", "display_name": "Scope", "account_uid": ACCOUNT["account_uid"], "binding": ACCOUNT,
    }}))
    page.route("**/api/im/links", lambda r: r.fulfill(json={"ok": True, "data": {
        "links": [{**ACCOUNT, "id": "channel", "active": True, "tested": True}],
    }}))
    return page, url


def flush(page):
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def test_manual_drafts_follow_peer_and_changed_detail_closes(ui):
    page, url = setup_ui(ui)
    peers = list(PEERS)
    page.route("**/api/monitor/counterparties", lambda r: r.fulfill(json={"ok": True, "data": peers}))
    page.route("**/api/monitor/detail?*", lambda r: r.fulfill(json={
        "ok": True, "data": [{"code": "DEEPPAGE", "name": "Historical security"}],
    }))
    page.route("**/api/bond/DEEPPAGE", lambda r: r.fulfill(json={"ok": True, "data": {
        "bond": {"code": "DEEPPAGE", "name": "Single-security lookup"},
    }}))
    sends = []
    def send(route):
        sends.append(route.request.post_data_json)
        route.fulfill(json={"ok": True, "data": {"cmd_id": "receipt-1"}})
    page.route("**/api/monitor/send", send)
    page.goto(url + "/#/monitor")
    card = lambda key: page.locator(".cp-panel .cp-card").filter(has_text=key)
    first, second = card("Peer-A"), card("Peer-B")
    draft = page.locator(".send-input")
    first.click()
    draft.fill("Draft only for A")
    second.click()
    expect(draft).to_have_value("")
    expect(page.locator(".send-btn")).to_be_disabled()
    draft.fill("Draft only for B")
    first.click()
    expect(draft).to_have_value("Draft only for A")
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/monitor/send"):
        page.locator(".send-btn").click()
    assert [(s["cp"], s["text"]) for s in sends] == [("Peer-A", "Draft only for A")]
    second.click()
    expect(draft).to_have_value("Draft only for B")
    page.get_by_role("button", name="询价明细", exact=True).click()
    detail = page.locator(".detail-mdl")
    expect(detail.locator("h2")).to_contain_text("Peer-B")
    with page.expect_request("**/api/bond/DEEPPAGE"):
        detail.locator(".dm-name").click()
    modal = page.locator(".bond-mdl")
    expect(modal.locator("h2")).to_have_text("Single-security lookup")
    modal.get_by_role("button", name="关闭债券详情").click()
    peers[:] = [PEERS[0]]
    expect(detail).to_have_count(0, timeout=8000)


def test_export_empty_selection_requires_explicit_all(ui):
    page, url = setup_ui(ui)
    page.route("**/api/monitor/counterparties", lambda r: r.fulfill(json={"ok": True, "data": []}))
    params = []
    def export(route):
        params.append(parse_qs(urlsplit(route.request.url).query))
        route.fulfill(status=409, json={"detail": "scope captured"})
    page.route("**/api/monitor/export?*", export)
    page.goto(url + "/#/monitor")
    page.get_by_role("button", name="导出记录").click()
    modal = page.locator(".export-mdl")
    action = modal.get_by_role("button", name="导出", exact=True)
    expect(action).to_be_disabled()
    assert not params
    modal.get_by_role("checkbox").check()
    with page.expect_response("**/api/monitor/export?*"):
        action.click()
    assert params[0]["scope"] == ["all"] and "peer" not in params[0]


@pytest.mark.parametrize("edit", ["unit", "value", "unit_back"])
def test_editing_pending_floor_cancels_old_apply(ui, edit):
    page, url = setup_ui(ui)
    bond = {"code": "SYN001.IB", "name": "Synthetic bond", "flowId": 1, "bondUniCode": "1",
            "issueTime": int(time() * 1000), "ob": "2.10", "status": "待询价"}
    page.route("**/api/bonds?*", lambda r: r.fulfill(json={"ok": True, "data": [bond],
                                                         "total": 1, "source": "public"}))
    page.route("**/api/bonds/resolve", lambda r: r.fulfill(json={"ok": True, "data": [bond]}))
    posts = []
    def floor(route):
        if route.request.method == "POST":
            posts.append(route.request.post_data_json)
        route.fulfill(json={"ok": True, "data": {"items": [], "bound": True}})
    page.route("**/api/im/inquiry/floor", floor)
    page.goto(url + "/#/quote")
    page.locator(".mkt-row input[type=checkbox]").first.check()
    dock = page.locator(".dock")
    apply = dock.get_by_role("button", name="应用到已选")
    page.evaluate("window.holdNext='/api/bonds/resolve'")
    apply.click()
    page.wait_for_function("typeof releaseHeld === 'function'")
    if edit in ("unit", "unit_back"):
        dock.get_by_role("button", name="相对估值").click()
        dock.locator('input').fill("2.0050")
        if edit == "unit_back":
            dock.get_by_role("button", name="绝对收益").click()
    else:
        dock.get_by_role("button", name="+", exact=True).click()
    page.evaluate("window.releaseHeld()")
    flush(page)
    assert posts == []
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path == "/api/im/inquiry/floor"):
        apply.click()
    if edit == "unit":
        assert posts[0]["kind"] == "yield" and posts[0]["value"] == "2.0050"
    else:
        assert posts[0]["kind"] == "bp" and posts[0]["bp"] == (2 if edit == "unit_back" else 3)


@pytest.mark.parametrize("late_error", [False, True])
def test_prior_catalog_cannot_replace_saved_binding(ui, late_error):
    page, url = setup_ui(ui)
    selected = dict(ACCOUNT)
    page.route("**/api/im/links", lambda r: r.fulfill(json={"ok": True, "data": {
        "links": [{**selected, "id": "channel", "active": True, "tested": True}],
    }}))
    page.route("**/api/im/mq-config", lambda r: r.fulfill(json={"ok": True, "data": {'can_manage':True,
        "configured": True, "applied": True, "credentials_set": True,
    }}))
    def directory(route):
        accounts = [{"account_uid": "slot-" + k, "updated_at": time(), "available": True} for k in ("A", "B")]
        route.fulfill(json={"ok": True, "data": {"selected": selected.copy(), "contract": "its-relay-path-v1",
            "workbenches": [{"workbench_id": "desk", "updated_at": time(), "accounts": accounts}]}})
    page.route("**/api/im/catalog", directory)
    def bind(route):
        selected.update(account_uid="slot-B", context_id="epoch-B", version=2)
        route.fulfill(json={"ok": True, "data": {"binding": selected, "contacts": {**selected,
            "contacts": [], "org": {"departments": [], "members": []}}, "connected": True}})
    page.route("**/api/im/binding/select", bind)
    page.goto(url + "/#/link")
    page.locator("#settings-nav-account").click()
    current = page.get_by_test_id("collector-current")
    expect(current).to_contain_text("slot-A")
    page.get_by_test_id("collector-account").select_option("slot-B")
    page.evaluate("window.holdNext='/api/im/catalog'")
    page.wait_for_function("typeof releaseHeld === 'function'", timeout=9000)
    page.get_by_test_id("collector-connect").click()
    expect(current).to_contain_text("slot-B")
    page.evaluate("v => { window.holdAsFailure = v; window.releaseHeld() }", late_error)
    flush(page)
    expect(page.get_by_test_id("collector-account-settings").locator("p.error")).to_have_count(0)
    expect(current).to_contain_text("slot-B")
    expect(page.locator(".settings-context")).to_contain_text("slot-B")
