"""详情弹窗独立验收：真实 Vue、合成公开行情与隔离的已绑定账号。"""
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect


AS_OF = datetime(2022, 11, 27, 12, tzinfo=timezone(timedelta(hours=8)))
CODE = "000100.IB"


def point(age, value):
    return {"t": int((AS_OF - timedelta(days=age)).timestamp()), "y": value}


def open_detail(ui, ages, viewport=(1600, 1000), today=87, single_channel=False):
    page, url, state, *_ = ui
    page.set_viewport_size({"width": 1600, "height": 1000})
    state["rfq_enabled"] = True
    state["bond_detail"] = {
        "bond": {"code": CODE, "name": "详情验收券", "status": "询价中", "clearing": "+1"},
        "hist": {"as_of": int(AS_OF.timestamp()), "avg_trade": [point(d, 2+d/100) for d in ages],
                 "cnbd_val": [point(d, 3+d/100) for d in ages]},
        "intra": {"bid": [{**point(0, 2+i/10), "t": int(AS_OF.timestamp())-60*i,
                           "clearing": "+1"} for i in range(min(3, len(ages)))]},
        "trades_total_today": today,
        "trades": [{"t": f"10:{i:02d}", "channel": "验收", "p": 2.1} for i in range(min(today or 0, 50))],
        "instructions": [{"group_id": f"G{i}", "our_side": "BUY", "target_volume": i+1,
                          "boundary": {"kind": "YIELD", "value": 2.1}} for i in range(40)],
    }
    if single_channel:
        bond = state["bond_detail"]["bond"]
        bond["name"] = "25GTHT04"
        page.route("**/api/bonds?*", lambda route: route.fulfill(json={'source':'public',
            "ok": True, "data": [bond], "total": 1, "hasMore": False, "nextBefore": 0,
        }))
        state["bond_detail"]["quotes"] = [{
            "channel": "验收渠道", "best_bid": 2.1, "best_ofr": 2.2,
            "best_bid_vol": 1234, "best_ofr_vol": 5678,
            "best_bid_side": "买", "best_ofr_side": "卖",
        }]
    if today is None:
        del state["bond_detail"]["trades_total_today"]
    state["counterparties_data"] = [{"id": f"P{i}", "name": f"验收对手{i}",
                                     "bonds": [{"code": CODE, "stage": "询价中"}]} for i in range(40)]
    page.goto(url + "/#/quote")
    page.locator(".mkt-row .name").first.click()
    modal = page.locator(".bond-mdl")
    expect(modal.locator(".tr-table tbody tr")).to_have_count(min(today or 0, 50))
    expect(modal.locator(".cp-card")).to_have_count(40)
    expect(modal.get_by_test_id("bond-own-instructions").locator("li")).to_have_count(40)
    page.set_viewport_size(dict(zip(("width", "height"), viewport)))
    modal.evaluate("el => Promise.all(el.getAnimations().map(a=>a.finished))")
    return page, modal


def cards(modal):
    return tuple(modal.locator(".card").filter(has=modal.page.get_by_text(label, exact=False)).last
                 for label in ("历史成交价格", "日内报价走势"))


@pytest.mark.parametrize("today", [0, None, 87], ids=["known-zero", "unknown", "capped"])
def test_today_count_remains_distinct_from_visible_recent_trades(ui, today):
    _, modal = open_detail(ui, [1], today=today)
    title = modal.locator(".trade-card .card-hd .muted")
    total = "今日总笔数未知" if today is None else f"今日 {today} 笔"
    expect(title).to_have_text(f"{total} · 展示 {min(today or 0, 50)} 笔")


@pytest.mark.parametrize("viewport", [(1600, 1000), (390, 760), (1280, 500)])
def test_three_lists_have_independent_scroll_and_last_item_is_reachable(ui, viewport):
    page, modal = open_detail(ui, [1], viewport)
    nav = modal.get_by_role("navigation")
    if viewport[0] <= 1050 or viewport[1] <= 650:
        expect(nav).to_be_visible()
    if nav.is_visible():
        for label, title in (("市场报价", "市场最优"), ("成交与走势", "历史成交价格"), ("成交与走势", "日内报价走势")):
            nav.get_by_role("button", name=label, exact=True).click()
            expect(modal.locator(".card-title").filter(has_text=title)).to_be_in_viewport()
    for selector, label in ((".tr-table tbody tr", "最近成交"), (".cp-card", "询价对手"),
                            (".own-instructions li", "内部意向")):
        if nav.is_visible():
            nav.get_by_role("button", name=label, exact=True).click()
        expect(modal.locator(selector).first).to_be_visible()
        last = modal.locator(selector).last
        result = last.evaluate("""el => {
            const modal = el.closest('.bond-mdl');
            const boundary = el.closest('.card');
            let host = el.parentElement;
            while (host && host !== modal && !(host.scrollHeight > host.clientHeight + 1 &&
                    /^(auto|scroll)$/.test(getComputedStyle(host).overflowY))) host = host.parentElement;
            if (!host || !boundary.contains(host)) return {local:false};
            host.scrollTop = host.scrollHeight;
            return {local:true, moved:host.scrollTop > 0,
                    end:el.getBoundingClientRect().bottom <= host.getBoundingClientRect().bottom + 1};
        }""")
        assert result == {"local": True, "moved": True, "end": True}, (selector, result)
        expect(last).to_be_visible()
        expect(last).to_be_in_viewport()
    assert modal.evaluate("el => el.scrollHeight <= el.clientHeight + 1 && el.scrollTop === 0")
    modal.locator(".x").click()
    expect(modal).to_be_hidden()


def test_chart_geometry_is_stable_from_empty_to_one_and_many_points(ui):
    baseline = None
    for ages in ([], [1], [1, 2, 3]):
        _, modal = open_detail(ui, ages)
        hist, intra = cards(modal)
        boxes = [c.bounding_box() for c in (hist, intra)]
        for key in ("x", "width", "height"):
            assert abs(boxes[0][key]-boxes[1][key]) <= 1, (key, boxes)
        assert boxes[0]["y"] + boxes[0]["height"] <= boxes[1]["y"] + 1
        if not ages:
            for c in (hist, intra):
                expect(c.get_by_text("暂无", exact=False).or_(c.get_by_text("尚无", exact=False)).first).to_be_visible()
            assert modal.locator("polyline").count() == 0
        plots = [c.locator("svg.chart").bounding_box() for c in (hist, intra)]
        assert all(p and p["height"] > 0 for p in plots)
        for key in ("x", "width", "height"):
            assert abs(plots[0][key]-plots[1][key]) <= 1, (key, plots)
        offsets = [plot["y"]-card["y"] for plot, card in zip(plots, boxes)]
        assert abs(offsets[0]-offsets[1]) <= 1, offsets
        actual = [*boxes, *plots]
        if baseline is None:
            baseline = actual
        else:
            for previous, current in zip(baseline, actual):
                for key in ("x", "y", "width", "height"):
                    assert abs(previous[key]-current[key]) <= 1, (ages, key, previous, current)
        if len(ages) == 1:
            for card in (hist, intra):
                dot = card.locator("svg circle").first
                expect(dot).to_be_visible()
                assert dot.evaluate("el => el.r.baseVal.value > 0")
        modal.locator(".x").click()
        expect(modal).to_be_hidden()


def test_periods_filter_both_history_series_by_as_of_and_leave_intraday_alone(ui):
    _, modal = open_detail(ui, [1, 9, 20, 55, 110, 240])
    hist, intra = cards(modal)
    intraday = intra.locator("polyline").evaluate_all("els => els.map(el=>el.getAttribute('points'))")
    for label, count in [("7D", 1), ("14D", 2), ("1M", 3), ("3M", 4), ("6M", 5)]:
        hist.get_by_text(label, exact=True).click()
        lengths = hist.locator("polyline").evaluate_all("els => els.map(el=>el.points.numberOfItems)")
        assert lengths == [count, count], (label, lengths)
        oldest = [1, 9, 20, 55, 110][count-1]
        expect(hist.locator("svg").get_by_text(f"{3+oldest/100:.4f}", exact=True)).to_be_visible()
        expect(hist.locator("svg").get_by_text("2.0100", exact=True)).to_be_visible()
        assert intra.locator("polyline").evaluate_all("els => els.map(el=>el.getAttribute('points'))") == intraday


@pytest.mark.parametrize("viewport", [(390, 760), (1280, 500)])
@pytest.mark.parametrize("ages", [[], [1, 2]], ids=["empty", "populated"])
def test_compact_combined_charts_are_both_fully_visible(ui, viewport, ages, record_property):
    _, modal = open_detail(ui, ages, viewport)
    entry = modal.get_by_role("navigation").get_by_role("button", name="成交与走势", exact=True)
    expect(entry).to_be_visible()
    entry.click()
    history, intraday = cards(modal)
    for layer, elements in (("cards", [history, intraday]),
                            ("plots", [c.locator("svg.chart") for c in (history, intraday)])):
        for element in elements:
            expect(element).to_be_in_viewport(ratio=1)
        upper, lower = [element.bounding_box() for element in elements]
        assert 0 < upper["height"] and 0 < lower["height"]
        assert upper["y"] + upper["height"] <= lower["y"] + 1
        for key in ("x", "width", "height"):
            assert abs(upper[key] - lower[key]) <= 1, (layer, key, upper, lower)
        record_property(layer + "_heights", f'{upper["height"]},{lower["height"]}')
    if not ages:
        expect(history.get_by_text("暂无已接入的历史成交序列", exact=True)).to_be_visible()
        expect(intraday.get_by_text("本服务尚无该券已采集的日内报价序列。", exact=True)).to_be_visible()
        expect(modal.locator("svg.chart polyline")).to_have_count(0)
    for frame in (modal, modal.locator(".mdl-bd")):
        assert frame.evaluate("el => el.scrollHeight <= el.clientHeight + 1 && el.scrollTop === 0")


def test_desktop_one_channel_bid_and_offer_volumes_are_unclipped(ui, tmp_path):
    _, modal = open_detail(ui, [], single_channel=True)
    expect(modal.get_by_role("heading", name="25GTHT04")).to_be_visible()
    market = modal.locator(".market-card")
    expect(market.locator(".chan")).to_have_count(1)
    for side, volume in (("bid", "1234"), ("ofr", "5678")):
        line = market.locator(f".best-card.{side} .bm")
        expect(line).to_contain_text(volume)
        expect(line).to_contain_text("(万)")
        # IntersectionObserver includes ancestor clips. No scrolling into view.
        expect(line).to_be_in_viewport(ratio=1)
        assert line.evaluate("""el => {
            const r = document.createRange();
            r.selectNodeContents(el);
            const text = r.getBoundingClientRect();
            const box = el.getBoundingClientRect();
            return text.left >= box.left-1 && text.right <= box.right+1 &&
                   text.top >= box.top-1 && text.bottom <= box.bottom+1;
        }""")
    modal.screenshot(path=tmp_path / "25GTHT04-single-channel.png")
