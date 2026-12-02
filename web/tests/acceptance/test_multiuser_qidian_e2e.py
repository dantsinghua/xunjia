"""Run two browser profiles against the real auth ledger, directory and binding database."""
from contextlib import ExitStack
import hashlib
import socket
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest
import uvicorn
from playwright.sync_api import expect

from deploy.upgrade_daemon import create_app as create_control
from server.app import _mount_web
from tests.institution_test_support import build_harness


@pytest.fixture(scope="module")
def built_web(tmp_path_factory):
    source = Path(__file__).resolve().parents[2]
    output = tmp_path_factory.mktemp("multiuser-dist")
    subprocess.run(["node", "node_modules/vite/bin/vite.js", "build", "--outDir", str(output)],
                   cwd=source, check=True, capture_output=True, timeout=180)
    return output


@pytest.fixture
def site(tmp_path, monkeypatch, built_web):
    system = build_harness(tmp_path / "institution", monkeypatch, selected=False)
    from tests.institution_test_support import enable_control_peer
    enable_control_peer(system)
    with system["stack"]:
        for account in ("slot-1", "slot-2", "slot-3"):
            system["seed"]("desk", account)
        system["refresh"]()
        # Exercise the same applied-directory gate that the settings page checks.
        system["runtime"].background_enabled = True
        system["runtime"].start()
        system["stack"].callback(system["runtime"].close)
        business = system["app"]
        config = business.state.auth.config
        prefix = tmp_path / "site"
        (prefix / "config").mkdir(parents=True)
        env = prefix / "config/xunjia.env"
        env.write_text(f"XUNJIA_SSO_SECRET={config.sso_secret}\nXUNJIA_AUTH_SECRET={config.session_secret}\n"
                       f"XUNJIA_STATE_DIR={config.state_dir}\n")
        env.chmod(0o600)
        control = create_control(prefix, background=False)
        monkeypatch.setenv("XUNJIA_WEB_DIST", str(built_web))
        _mount_web(business)

        async def routes(scope, receive, send):
            # The deployed reverse proxy removes /xunjia and routes the recovery API separately.
            path = scope["path"].removeprefix("/xunjia")
            scope = {**scope, "path": path, "raw_path": path.encode()}
            target = control if path in ("/api/auth/sso", "/upgrade-recovery") or path.startswith("/api/system/upgrade") else business
            await target(scope, receive, send)

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            server = uvicorn.Server(uvicorn.Config(routes, lifespan="off", log_level="critical", access_log=False))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{listener.getsockname()[1]}/xunjia", system
            finally:
                server.should_exit = True
                thread.join(10)
                assert not thread.is_alive()


def login_link(site, user, *, recovery=False, offset=0):
    base, system = site
    name = "Trader " + user
    stamp = str(int(system["clock"][0]) + offset)
    secret = system["app"].state.auth.config.sso_secret
    signature = hashlib.md5(f"{user}|{name}|{stamp}|{secret}".encode()).hexdigest()
    proof = urlencode(dict(userName=user, nickName=name, ts=stamp, sign=signature))
    return f"{base}/upgrade-recovery?{proof}" if recovery else f"{base}/?{proof}#/link"


def identity(page):
    return page.locator(".mast .online b")


def new_profile(browser, stack):
    profile = browser.new_context()
    stack.callback(profile.close)
    return profile


def open_settings(page, site, owner):
    page.goto(login_link(site, owner))
    expect(identity(page)).to_have_text("Trader " + owner)
    page.locator("#settings-nav-account").click()
    page.get_by_test_id("collector-workbench").select_option("desk")


def bind_account(page, account):
    page.get_by_test_id("collector-account").select_option(account)
    with page.expect_response(lambda r: r.url.endswith("/api/im/binding/select")) as result:
        page.get_by_test_id("collector-connect").click()
    assert result.value.status == 200
    expect(page.get_by_test_id("collector-contacts")).to_contain_text(account)


def test_distinct_owners_claim_switch_and_release(site, browser):
    """A stale selection is rejected on the server even before the other browser refreshes."""
    _, system = site
    with ExitStack() as stack:
        a = new_profile(browser, stack).new_page()
        b = new_profile(browser, stack).new_page()
        open_settings(a, site, "alice")
        open_settings(b, site, "bob")
        b.get_by_test_id("collector-account").select_option("slot-1")
        # Keep Bob's already-read catalog on screen while Alice submits a claim.
        stale = b.evaluate("""async () => (await fetch('/xunjia/api/im/catalog', {
          headers:{Authorization:'Bearer '+localStorage.xj_auth_token}})).json()""")
        b.route("**/api/im/catalog", lambda route: route.fulfill(json=stale))
        bind_account(a, "slot-1")
        with b.expect_response(lambda r: r.url.endswith("/api/im/binding/select")) as conflict:
            b.get_by_test_id("collector-connect").click()
        assert conflict.value.status == 409
        assert conflict.value.json()["code"] == "COLLECTOR_ACCOUNT_OCCUPIED"
        b.unroute("**/api/im/catalog")
        with b.expect_response(lambda r: r.url.endswith("/api/im/catalog/refresh")):
            b.get_by_test_id("collector-refresh").click()
        b.get_by_test_id("collector-workbench").select_option("desk")
        option = b.get_by_test_id("collector-account").locator('option[value="slot-1"]')
        expect(option).to_have_attribute("disabled", "")
        expect(option).to_contain_text("alice")
        bind_account(b, "slot-2")
        bind_account(a, "slot-3")
        assert system["repository"].binding_for("alice")["account_uid"] == "slot-3"
        assert system["repository"].binding_for("bob")["account_uid"] == "slot-2"
        b.get_by_test_id("collector-refresh").click()
        expect(option).to_be_enabled()
        expect(option).not_to_contain_text("alice")
        bind_account(b, "slot-1")


@pytest.mark.parametrize("recovery", [False, True], ids=["workbench", "recovery"])
def test_portal_replaces_current_session_across_tabs_only(site, browser, recovery):
    base, system = site
    auth = system["app"].state.auth
    with ExitStack() as stack:
        a = new_profile(browser, stack)
        first = a.new_page()
        first.goto(login_link(site, "alice"))
        expect(identity(first)).to_have_text("Trader alice")
        old = first.evaluate("localStorage.xj_auth_token")
        other = new_profile(browser, stack).new_page()
        other.goto(login_link(site, "alice", offset=1))
        expect(identity(other)).to_have_text("Trader alice")
        independent = other.evaluate("localStorage.xj_auth_token")
        assert old != independent

        tab = a.new_page()
        suspended = a.new_cdp_session(first)
        suspended.send("Page.setWebLifecycleState", {"state": "frozen"})
        tab.goto(login_link(site, "bob", recovery=recovery))
        if recovery:
            expect(tab.locator("#refresh")).to_be_enabled()
        else:
            expect(identity(tab)).to_have_text("Trader bob")
        suspended.send("Page.setWebLifecycleState", {"state": "active"})
        first.bring_to_front()
        expect(identity(first)).to_have_text("Trader bob")
        old_session_valid = auth.verify_token(old) is not None
        assert not old_session_valid
        assert auth.verify_token(independent).user_id == "alice"
        first.reload()
        expect(identity(first)).to_have_text("Trader bob")
        other.goto(base + "/#/link")
        expect(identity(other)).to_have_text("Trader alice")


def test_signed_hash_can_switch_users_in_an_open_tab(site, browser):
    base, system = site
    with ExitStack() as stack:
        page = new_profile(browser, stack).new_page()
        page.goto(login_link(site, "alice"))
        expect(identity(page)).to_have_text("Trader alice")
        old = page.evaluate("localStorage.xj_auth_token")
        query = login_link(site, "bob").split("?", 1)[1].split("#", 1)[0]
        page.goto(base + "/#/link?" + query)
        expect(identity(page)).to_have_text("Trader bob")
        assert "sign=" not in page.url
        old_session_valid = system["app"].state.auth.verify_token(old) is not None
        assert not old_session_valid
