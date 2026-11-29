"""Current market details are authoritative and scoped to a single exact bond code."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize(("payload", "reason"), [
    ({"quotes": [], "hist": {}}, "缺少债券资料"),
    ({"bond": {"code": "OTHER.IB", "name": "Wrong security"}}, "债券详情与所选券码不一致"),
])
def test_invalid_detail_never_uses_market_list_as_a_replacement(ui, payload, reason):
    page, url, *_ = ui
    page.route("**/api/monitor/counterparties", lambda r: r.fulfill(json={
        "ok": True, "data": [{"id": "peer", "name": "Synthetic peer"}],
    }))
    page.route("**/api/monitor/detail?*", lambda r: r.fulfill(json={
        "ok": True, "data": [{"code": "WANTED.IB", "name": "Selected security"}],
    }))
    page.route("**/api/bond/WANTED.IB", lambda r: r.fulfill(json={"ok": True, "data": payload}))
    page.goto(url + "/#/monitor")
    page.locator(".cp-panel .cp-card").first.click()
    page.get_by_role("button", name="询价明细", exact=True).click()

    reads = []
    def market_request(request):
        path = urlsplit(request.url).path
        if path.startswith(("/api/bond/", "/api/bonds")):
            reads.append(path)
    page.on("request", market_request)
    page.locator(".detail-mdl .dm-name").click()
    expect(page.locator(".bond-mdl .loading")).to_contain_text(reason)
    assert reads == ["/api/bond/WANTED.IB"]
