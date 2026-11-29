"""机构通讯录失败重试、缓存变更和轮询超时的浏览器验收。"""
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from test_rfq_authorization import open_rfq
from test_rfq_org_recovery import FRIENDS, ORG


def directory_api(page, initial):
    backend = {"state": initial, "refreshes": 0, "stamp": time.time()}

    def respond(route):
        if parse_qs(urlsplit(route.request.url).query).get("refresh") == ["1"]:
            backend["refreshes"] += 1
        state = backend["state"]
        route.fulfill(json={"ok": True, "data": {
            "org": ORG if state == "ready" else {}, "contacts": FRIENDS,
            "org_updated_at": backend["stamp"], "org_state": state, "org_error": "ORG_PROBE_FAILED" if state == "error" else None,
        }})

    page.route("**/api/im/contacts*", respond)
    return backend


def select_member(modal):
    modal.get_by_role("button", name=re.compile("验收部门")).click()
    member = modal.get_by_role("button", name=re.compile("验收成员"))
    member.click()
    expect(member).to_have_class(re.compile(r"\bon\b"))


def test_old_error_manual_retry_polls_until_new_publication(ui):
    page = ui[0]
    backend = directory_api(page, "error")
    _, modal = open_rfq(ui)
    retry = modal.get_by_test_id("rfq-read-book")
    expect(retry).to_be_enabled()
    with page.expect_response(re.compile(r"/contacts\?refresh=1$")):
        retry.click()
    backend["state"] = "ready"
    select_member(modal)
    assert backend["refreshes"] == 1


@pytest.mark.parametrize("initial", ["ready", "empty"])
def test_reopen_revalidates_authoritative_snapshot_without_sync(ui, initial):
    page = ui[0]
    backend = directory_api(page, initial)
    _, modal = open_rfq(ui)
    empty = modal.get_by_text("采集端已读取，组织架构为空")
    dept = modal.get_by_role("button", name=re.compile("验收部门"))
    expect(dept if initial == "ready" else empty).to_be_visible()
    modal.get_by_role("button", name="取消", exact=True).click()
    backend["state"] = "empty" if initial == "ready" else "ready"
    page.get_by_role("button", name="开始询价", exact=True).click()
    expect(empty if initial == "ready" else dept).to_be_visible()
    assert backend["refreshes"] == 0


def test_publication_after_deadline_recovered_by_read_only_retry(ui):
    page = ui[0]
    page.clock.install()
    backend = directory_api(page, "unreported")
    with page.expect_response(re.compile(r"/contacts\?refresh=1$")):
        _, modal = open_rfq(ui)
    page.clock.fast_forward(60_000)
    retry = modal.get_by_test_id("rfq-read-book")
    expect(retry).to_be_enabled()
    expect(modal.get_by_test_id("rfq-book").locator("button.person")).to_have_count(17)
    backend["state"] = "ready"
    retry.click()
    select_member(modal)
    assert backend["refreshes"] == 1


@pytest.mark.parametrize("initial", ["ready", "empty"])
def test_stale_authoritative_snapshot_requests_one_refresh(ui, initial):
    page = ui[0]
    backend = directory_api(page, initial)
    backend["stamp"] -= 2 * 86400
    with page.expect_response(re.compile(r"/contacts\?refresh=1$")):
        _, modal = open_rfq(ui)
    backend.update(state="empty" if initial == "ready" else "ready", stamp=time.time())
    if initial == "ready":
        expect(modal.get_by_text("采集端已读取，组织架构为空")).to_be_visible()
    else:
        select_member(modal)
    assert backend["refreshes"] == 1
