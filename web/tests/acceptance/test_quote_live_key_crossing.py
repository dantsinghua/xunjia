"""A late broker update crosses the continuation of a live, multi-page scan."""
import json
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect


def test_late_broker_quote_remains_reachable_across_scan(ui):
    page, url, _, _, _ = ui
    page.clock.install()
    books = {}
    all_names = set()
    for number in range(951, 1151):
        name = f"跨页验收券-{number}"
        all_names.add(name)
        books[number] = {
            "code": f"{number:06d}.IB", "name": name, "bondUniCode": str(number),
            "flowId": 2 * number, "issueTime": 1800000000000 + 2 * number,
            "ob": 2.1, "oo": 2.2, "status": "待询价", "term": "2Y",
            "bondType": "中票", "clearing": "+1", "firmness": "实盘", "tags": [],
        }

    expanded = False
    moved = False
    bridge_seen = False
    reads = []

    def reply(route, **data):
        route.fulfill(json={"ok": True, **data})

    def bonds(route):
        nonlocal moved, bridge_seen
        query = parse_qs(urlsplit(route.request.url).query)
        spec = json.loads(query["filter"][0])
        if (spec["channel"], str(spec["broker"])) != ("broker", "7"):
            route.fallback()
            return
        before = int(query["before"][0])
        uni = query.get("beforeUni", ["0"])[0]
        reads.append((before, uni))
        ordered = sorted(books.values(), key=lambda r: (r["flowId"], r["bondUniCode"]), reverse=True)
        total = 200 if expanded else 50
        if before:
            ordered = [r for r in ordered if (r["flowId"], r["bondUniCode"]) < (before, uni)]
        eligible = [r for r in ordered if expanded or r["flowId"] <= 2000]
        limit = int(query["limit"][0])
        rows = eligible[:limit]
        reply(route, data=rows, total=total, hasMore=len(eligible) > limit,
              nextBefore=rows[-1]["flowId"] if rows else 0,
              nextUni=rows[-1]["bondUniCode"] if rows else "0", source="public")
        # The second added page is already captured by the response above. The
        # delayed broker quote now belongs inside that already-read interval.
        if expanded and before == 2202 and not moved:
            books[1001] = {**books[1001], "flowId": 2151, "issueTime": 1800000002151}
            moved = True
        if moved and before == 2102:
            bridge_seen = True

    def resolve(route):
        selection = route.request.post_data_json["selection"]
        codes = selection.get("windcodes", [])
        reply(route, data=[r for r in books.values() if r["code"] in codes])

    page.route("**/api/brokers", lambda route: reply(route, data=[{"id": 7, "name": "合成经纪商"}]))
    page.route("**/api/bonds?*", bonds)
    page.route("**/api/bonds/resolve", resolve)
    page.goto(url + "/#/quote")
    page.get_by_test_id("chan-broker").click()
    page.get_by_test_id("broker-current").click()
    page.locator('[data-broker-id="7"]').click()

    footer = page.locator(".load-more")
    expect(footer).to_contain_text("50 / 50")
    scroller = page.locator(".table-scroll")
    scroller.evaluate("el => { el.scrollTop = 420; el.dispatchEvent(new Event('scroll')) }")
    expanded = True
    for _ in range(8):
        page.clock.run_for(1500)
        if bridge_seen and "200" in footer.inner_text():
            break
    assert moved and bridge_seen, f"未经过预设的两次续页边界：{reads}"
    expect(footer).to_contain_text("/ 200")

    # Inspect all virtualized rows by their user-visible names. Disable polling
    # while reading the frozen final book so the viewport sweep is independent
    # of timer delivery and never confuses a temporarily unrendered row with loss.
    page.clock.pause_at(page.evaluate("new Date(Date.now() + 2000).toISOString()"))
    next_button = footer.get_by_role("button", name="加载更多")
    for _ in range(4):
        if not next_button.is_enabled():
            break
        next_button.evaluate("el => el.click()")
        page.wait_for_function("() => !document.querySelector('.load-more .spin')")

    seen = set()
    for offset in range(0, 220 * 42, 5 * 42):
        scroller.evaluate("(el, y) => { el.scrollTop = y; el.dispatchEvent(new Event('scroll')) }", offset)
        page.evaluate("() => Promise.resolve()")
        seen.update(scroller.locator(".mkt-row .name").all_text_contents())
    assert seen == all_names, f"可遍历 {len(seen)}/200，缺失 {sorted(all_names - seen)}，额外 {sorted(seen - all_names)}"
