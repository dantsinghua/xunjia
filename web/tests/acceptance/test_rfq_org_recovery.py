"""机构通讯录恢复：真实 Vue 弹窗，隔离 HTTP 与消息通道。"""
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from test_rfq_authorization import open_rfq


FRIENDS = [{"uin": str(810000 + i), "name": f"验收好友{i}"} for i in range(17)]
ORG = {
    "departments": [{"id": "qa", "parent_id": "", "name": "验收部门", "order": 1}],
    "members": [{"department_id": "qa", "uin": "820001", "name": "验收成员", "order": 1}],
}


def reply(route, state):
    route.fulfill(json={"ok": True, "data": {
        "contacts": FRIENDS, "org": ORG if state == "ready" else {},
        "source": "contacts", "org_state": state,
    }})


def intercept_book(page, initial="unreported"):
    calls = []
    held_polls = []

    def handle(route):
        query = parse_qs(urlsplit(route.request.url).query)
        assert route.request.method == "GET"
        if query.get("refresh") == ["1"]:
            calls.append("refresh")
        else:
            assert not query
            calls.append("read")
            if "refresh" in calls:
                held_polls.append(route)
                return
        reply(route, initial)

    page.route("**/api/im/contacts*", handle)
    return calls, held_polls


def wait_for_poll(page, held):
    # Pump Playwright events until the intercepted read is outstanding.
    import time
    deadline = time.monotonic() + 8
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(50)
    assert len(held) == 1


def test_unreported_with_friends_refreshes_once_then_selects_polled_member(ui):
    page = ui[0]
    calls, held = intercept_book(page)
    _, modal = open_rfq(ui)
    book = modal.get_by_test_id("rfq-book")
    wait_for_poll(page, held)
    expect(book.locator("button.person")).to_have_count(17)
    expect(book.get_by_text("工作台尚未收到组织架构")).to_be_visible()
    assert calls[-2:] == ["refresh", "read"]
    reply(held.pop(), "ready")
    book.get_by_role("button", name=re.compile("验收部门")).click()
    member = book.get_by_role("button", name=re.compile("验收成员"))
    member.click()
    expect(member).to_have_class(re.compile(r"\bon\b"))
    expect(book.get_by_test_id("rfq-read-book")).to_have_count(0)
    assert calls.count("refresh") == 1


def test_authoritative_empty_keeps_friends_without_refresh_on_reopen(ui):
    page = ui[0]
    calls, _ = intercept_book(page, "empty")
    _, modal = open_rfq(ui)
    for opening in range(2):
        if opening:
            page.get_by_role("button", name="开始询价", exact=True).click()
        book = modal.get_by_test_id("rfq-book")
        expect(book.get_by_text("采集端已读取，组织架构为空")).to_be_visible()
        expect(book.locator("button.person")).to_have_count(17)
        expect(book.get_by_test_id("rfq-read-book")).to_have_count(0)
        modal.get_by_role("button", name="取消", exact=True).click()
    assert calls and set(calls) == {"read"}


def test_closed_modal_ignores_late_ready_poll(ui):
    page = ui[0]
    calls, held = intercept_book(page)
    _, modal = open_rfq(ui)
    wait_for_poll(page, held)
    modal.get_by_role("button", name="取消", exact=True).click()
    expect(modal).to_be_hidden()
    reply(held.pop(), "ready")
    # A new read confirms empty. A leaked ready snapshot would suppress this read.
    page.route("**/api/im/contacts*", lambda route: reply(route, "empty"))
    page.get_by_role("button", name="开始询价", exact=True).click()
    book = modal.get_by_test_id("rfq-book")
    expect(book.get_by_text("采集端已读取，组织架构为空")).to_be_visible()
    expect(book.locator("button.dept-btn")).to_have_count(0)
    assert calls.count("refresh") == 1
