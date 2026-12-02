"""A chat export must carry an explicit target on the authenticated binding."""
import asyncio
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook
from starlette.requests import Request

from server.db import Database
from server.negotiation.http import router
from server.negotiation.prices import InvalidFact


def streamed_body(response):
    async def collect():
        return b''.join([chunk async for chunk in response.body_iterator])
    return asyncio.run(collect())


@pytest.fixture
def export():
    db = Database("sqlite:///:memory:")
    selected = {"account_uid": "account", "workbench_id": "desk"}
    store = SimpleNamespace(binding_for=lambda owner: selected, db=db)
    app = router(SimpleNamespace(store=store, commands_core=None), None, None, None)
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/monitor/export")
    with db.transaction() as tx:
        tx.execute("CREATE TABLE xj2_audit(owner_id,kind,entity_id,data_json)")
        tx.execute("CREATE TABLE xj2_thread(thread_id,owner_id,account_uid,workbench_id,peer_uid)")
        tx.execute("CREATE TABLE xj2_message(thread_id,ingest_revision,historical,occurred_at,direction,text,message_id)")
        stamp = datetime(2026, 11, 28, 5, tzinfo=timezone.utc).timestamp()
        for i, (owner, account, desk, peer) in enumerate([
            ("owner", "account", "desk", "A"), ("owner", "account", "desk", "B"),
            ("other", "account", "desk", "A"), ("owner", "old", "desk", "A"),
            ("owner", "account", "old", "A"),
        ]):
            tx.execute("INSERT INTO xj2_thread VALUES(?,?,?,?,?)", (i, owner, account, desk, peer))
            tx.execute("INSERT INTO xj2_message VALUES(?,?,?,?,?,?,?)", (i, 1, 0, stamp, "in", peer, i))

    def run(params, *, request_context=None, rebind=False):
        reads = iter(("current", "changed" if rebind else "current"))
        store.binding_for = lambda owner: {**selected, "context_id": next(reads)}
        headers = [(b"x-xunjia-context", request_context.encode())] if request_context else []
        req = Request({"type": "http", "headers": headers, "query_string": urlencode(params).encode()})
        req.state.user = SimpleNamespace(user_id="owner")
        return endpoint(req, "2026-11-28", "2026-11-28", **dict(params))
    return run


@pytest.mark.parametrize(("params", "peers"), [
    ([('scope', 'single'), ('peer', 'B')], ['B']),
    ([('scope', 'all')], ['A', 'B']),
])
def test_workbook_scope(export, params, peers):
    response = export(params)
    book = load_workbook(BytesIO(streamed_body(response)), read_only=True)
    try:
        assert [r[2] for r in book.active.iter_rows(min_row=2, values_only=True)] == peers
    finally:
        book.close()


@pytest.mark.parametrize("params", [
    [],
    [('peer', '')],
    [('scope', 'single')],
    [('scope', '')],
    [('scope', 'all'), ('peer', 'A')],
    [('scope', 'all'), ('peer', '')],
    [('scope', 'all'), ('scope', 'single')],
    [('scope', 'other')],
    [('peer', 'A'), ('peer', 'B')],
    [('peer', ' ')],
    [('peer', 'A')],
])
def test_rejects_ambiguous_export(export, params):
    with pytest.raises(InvalidFact):
        export(params)


def test_monitor_export_http_errors_are_explicit(tmp_path):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.auth import AuthConfig, AuthUser

    app = create_app(database_url="sqlite:///" + str(tmp_path / "export.db"),
                     auth_config=AuthConfig("synthetic", "s" * 32, state_dir=str(tmp_path / "state")), enable_background=False)
    token = app.state.auth.issue_token(AuthUser("export-qa", "QA"))
    headers = {"Authorization": "Bearer " + token}
    with TestClient(app) as client:
        for query, expected in [("peer=a", 422), ("scope=unknown", 422), ("scope=single", 400),
                                ("scope=all&peer=a", 400), ("scope=all&scope=single&peer=a", 400)]:
            response = client.get("/api/monitor/export?" + query, headers=headers)
            assert response.status_code == expected
            assert "content-disposition" not in response.headers
@pytest.mark.parametrize(("context", "rebind"), [("old", False), ("current", True)])
def test_binding_switch_discards_export(export, context, rebind):
    with pytest.raises(HTTPException) as error:
        export([("scope", "all")], request_context=context, rebind=rebind)
    assert error.value.status_code == 409
