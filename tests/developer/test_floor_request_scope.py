"""Late floor writes must not land in the newly selected institutional binding."""
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.negotiation.application_store import ApplicationStore
from server.negotiation.http import router


def call_floor(current_context, request_context, *, switch_before_write=False):
    store = ApplicationStore("sqlite:///:memory:", initialize=True)
    original_write = store.write
    def replace_binding(context):
        with original_write("owner") as tx:
            tx.execute("INSERT OR REPLACE INTO xj2_binding VALUES(?,?,?,?,?,?)",
                       ("owner", "account", "desk", "oss", 1, json.dumps({"context_id": context})))
    replace_binding(current_context)
    if switch_before_write:
        # The request has its original context. A second writer now commits a rebind.
        def write_after_rebind(owner):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(replace_binding, "new-context").result(timeout=5)
            return original_write(owner)
        store.write = write_after_rebind
    app = router(SimpleNamespace(store=store, commands_core=None), None, None, None)
    endpoint = next(route.endpoint for route in app.routes if route.path == '/api/im/inquiry/floor' and "POST" in route.methods)
    headers = [(b"x-xunjia-context", request_context.encode())] if request_context else []
    req = Request({"type": "http", "headers": headers})
    req.state.user = SimpleNamespace(user_id="owner")
    try:
        endpoint(req, {"kind": "bp", "bp": "2", "codes": ["SIM001.IB"]})
        status = 200
    except HTTPException as exc:
        status = exc.status_code
    return status, store.preferences("owner").get("floors", {})


@pytest.mark.parametrize(("stored", "requested", "status"), [
    ("new-context", "old-context", 409), ("new-context", "", 409), ("", "old-context", 409),
    ("new-context", "new-context", 200), ("", "", 200),
])
def test_binding_identity_is_checked_before_write(stored, requested, status):
    code, floors = call_floor(stored, requested)
    assert code == status
    assert bool(floors) == (status == 200)


def test_binding_change_before_floor_transaction_is_rejected():
    assert call_floor("old-context", "old-context",
                      switch_before_write=True) == (409, {})
