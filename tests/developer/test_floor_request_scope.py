"""Late floor writes must not land in the newly selected institutional binding."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.negotiation.application_store import ApplicationStore
from server.negotiation.http import router


def call_floor(path, current_context, request_context, *, switch_while_resolving=False):
    store = ApplicationStore("sqlite:///:memory:", initialize=True)
    def replace_binding(context):
        with store.write("owner") as tx:
            tx.execute("INSERT OR REPLACE INTO xj2_binding VALUES(?,?,?,?,?,?)",
                       ("owner", "account", "desk", "oss", 1, json.dumps({"context_id": context})))
    replace_binding(current_context)
    def resolve(owner, selection):
        if switch_while_resolving:
            replace_binding("new-context")
        return [{"code": "SIM001.IB"}]
    app = router(SimpleNamespace(store=store, commands_core=None), SimpleNamespace(resolve=resolve), None, None)
    endpoint = next(route.endpoint for route in app.routes if route.path == path and "POST" in route.methods)
    headers = [(b"x-xunjia-context", request_context.encode())] if request_context else []
    req = Request({"type": "http", "headers": headers})
    req.state.user = SimpleNamespace(user_id="owner")
    try:
        endpoint(req, {"kind": "bp", "bp": "2", "codes": ["SIM001.IB"]})
        status = 200
    except HTTPException as exc:
        status = exc.status_code
    return status, store.preferences("owner").get("floors", {})


@pytest.mark.parametrize("path", ["/api/im/inquiry/floor", "/api/instruction/floor"])
@pytest.mark.parametrize(("stored", "requested", "status"), [
    ("new-context", "old-context", 409), ("new-context", "", 409), ("", "old-context", 409),
    ("new-context", "new-context", 200), ("", "", 200),
])
def test_binding_identity_is_checked_before_write(path, stored, requested, status):
    code, floors = call_floor(path, stored, requested)
    assert code == status
    assert bool(floors) == (status == 200)


def test_binding_changed_during_legacy_selection_is_rejected():
    assert call_floor("/api/instruction/floor", "old-context", "old-context",
                      switch_while_resolving=True) == (409, {})
