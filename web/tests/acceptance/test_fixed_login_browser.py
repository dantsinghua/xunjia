"""The managed login UI uses a password-only request and the existing session UX."""
import secrets
from urllib.parse import urlsplit

from playwright.sync_api import expect


def test_managed_fixed_login_and_logout(browser, frontend_url):
    password = secrets.token_hex(20)
    wrong = secrets.token_hex(20)
    token = secrets.token_hex(24)
    display_name = "联调验收员"
    logins, portal_requests, logouts = [], [], []
    with browser.new_context() as context:
        page = context.new_page()
        page.set_default_timeout(8000)
        page.add_init_script("""
            window.qaStorageWrites = [];
            const set = Storage.prototype.setItem;
            Storage.prototype.setItem = function(key, value) {
                window.qaStorageWrites.push([key, value]);
                return set.call(this, key, value);
            };
        """)

        def api(route):
            path = urlsplit(route.request.url).path
            if path.endswith("/auth/sso-config"):
                return route.fulfill(json={"ok": True, "dev_login": False, "fixed_login": True,
                                           "fixed_display_name": display_name})
            if path.endswith("/auth/fixed-login"):
                request = route.request
                logins.append((request.method, request.post_data_json))
                if request.post_data_json == {"password": password}:
                    return route.fulfill(json={"ok": True, "token": token, "user_id": "qa-fixed",
                                               "display_name": display_name})
                return route.fulfill(status=401, json={"ok": False, "hint": "联调口令错误"})
            if path.endswith("/auth/business-sso"):
                portal_requests.append(path)
                return route.fulfill(status=401, json={"ok": False})
            if path.endswith("/auth/me"):
                if route.request.headers.get("authorization") == f"Bearer {token}":
                    return route.fulfill(json={"ok": True, "data": {"user_id": "qa-fixed",
                                              "display_name": display_name, "account_uid": None, "binding": None}})
                return route.fulfill(status=401, json={"ok": False})
            if path.endswith("/auth/logout"):
                logouts.append(route.request.headers.get("authorization"))
            return route.fulfill(json={"ok": True, "data": {}})

        context.route(frontend_url.rstrip("/") + "/api/**", api)
        context.route_web_socket("**/ws/quote", lambda socket: socket.close())
        page.goto(frontend_url.rstrip("/") + "/#/monitor")
        form = page.get_by_test_id("xj-fixed-login")
        expect(form.get_by_text(display_name)).to_be_visible()
        expect(form.locator("input:enabled")).to_have_count(1)
        field = form.locator("input[type=password]")
        for value in (wrong, password):
            field.fill(value)
            form.get_by_role("button", name="登录并进入").click()
            if value == wrong:
                expect(page.get_by_text("联调口令错误", exact=True)).to_be_visible()
                expect(field).to_have_value("")
        expect(page.locator("header").get_by_text(display_name)).to_be_visible()
        assert page.url.endswith("/#/monitor")
        assert logins == [("POST", {"password": wrong}), ("POST", {"password": password})]
        assert not portal_requests
        assert page.evaluate("""values => values.every(v => !JSON.stringify([
            location.href, localStorage, sessionStorage, document.cookie, window.qaStorageWrites
        ]).includes(v))""", [wrong, password])
        page.reload()
        expect(page.locator("header").get_by_text(display_name)).to_be_visible()
        with page.expect_response(lambda response: urlsplit(response.url).path.endswith("/auth/logout")):
            page.get_by_role("button", name="退出登录").click()
        expect(field).to_have_value("")
        assert logouts == [f"Bearer {token}"]
        assert page.evaluate("token => !Object.values(localStorage).includes(token)", token)
