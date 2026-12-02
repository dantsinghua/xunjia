from playwright.sync_api import expect


def test_logout_while_collector_directory_is_loading(ui):
    page, url, *_ = ui
    page.route("**/api/im/mq-config", lambda route: route.fulfill(json={
        "ok": True, "data": {'can_manage':True,"configured": True, "applied": True, "credentials_set": True},
    }))
    page.add_init_script("""
        const originalFetch = window.fetch.bind(window);
        window.lateChannelReads = 0;
        window.fetch = (resource, init) => {
            const path = new URL(resource, location.href).pathname;
            if (path === '/api/im/catalog') {
                return new Promise(resolve => {
                    window.releaseDirectory = () => resolve(Response.json({
                        ok: true, data: {workbenches: [], selected: null}
                    }));
                });
            }
            if (path === '/api/im/links' && !localStorage.getItem('xj_auth_token'))
                window.lateChannelReads++;
            return originalFetch(resource, init);
        };
    """)
    page.goto(url + "/#/link")
    page.wait_for_function("typeof window.releaseDirectory === 'function'")
    page.locator(".logout").click()
    expect(page.get_by_test_id("xj-login-gate")).to_be_visible()
    page.evaluate("""async () => {
        window.releaseDirectory();
        await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
    }""")
    assert page.evaluate("window.lateChannelReads") == 0
