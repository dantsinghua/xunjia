"""Opted-in local ledgers must permit retirement without credentials or a host.

No erasure substitute is installed when the new entry point is absent. The
old stored bytes remain observable and provide the initial behavioral RED.
"""
import os
import sqlite3

import pytest

from relay.protocol import Binding, Codec
from server import transports
from server.receiver_ledger import ReceiverLedger
from test_collector_replica_retention_20261102 import (
    local, event, command, receive_command, START, DAY, BODY,
)
from test_collector_replica_retention_boundaries_20261102 import scope


def identity(path):
    return {"fsid": os.statvfs(path).f_fsid, "inode": path.lstat().st_ino}


def keyless(path, owner, file_id, deadlines, now, limit=50):
    hook = getattr(transports, "scrub_retained_replicas", None)
    if callable(hook):
        return hook(path=path, owner_scope=owner, file_identity=file_id,
                    source_deadlines=deadlines, now=now, limit=limit)


def forbid_codec(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("retired cleanup constructed or used a credential-dependent codec")
    monkeypatch.setattr(Codec, "__init__", forbidden)
    monkeypatch.setattr(Codec, "_authenticated", forbidden)
    monkeypatch.setattr(Binding, "__init__", forbidden)


def test_keyless_entry_point_is_explicit():
    assert callable(getattr(transports, "scrub_retained_replicas", None)), \
        "missing explicitly scoped cleanup-only entry point"


@pytest.mark.parametrize("table,column,control", [
    ("tx_event", "data", "id,seq,original_hash,uploaded,replay"),
    ("tx_packet", "blob", "id,fingerprint,expires,replay"),
    ("ip_delivery", "blob", "id,kind,fingerprint,first_at,last_at,attempts,acked"),
])
def test_keyless_publication_preserves_control_and_erases_body(local, monkeypatch, table, column, control):
    store = local.port.store
    deadlines = {"event:event-one": START + 30 * DAY}
    owner, path = scope(store), store.path
    store.scrub_replica_bodies(owner_scope=owner, source_deadlines=deadlines,
                              now=START, limit=50)
    local.port.publish_event(event())
    with sqlite3.connect(path) as db:
        before = list(db.execute(f"SELECT {control} FROM {table}"))
        assert before and db.execute(f"SELECT {column} FROM {table}").fetchone()[0]
    file_id = identity(path)
    local.port = store = None
    forbid_codec(monkeypatch)
    counts = keyless(path, owner, file_id, deadlines, START + 31 * DAY)
    with sqlite3.connect(path) as db:
        assert list(db.execute(f"SELECT {control} FROM {table}")) == before
        value = db.execute(f"SELECT {column} FROM {table}").fetchone()[0]
    if column == "blob":
        assert not value, f"{table} retains body bytes when credentials are unavailable"
    else:
        assert BODY not in value, "retired transport plaintext survives"
    assert counts["scrubbed"] > 0


@pytest.mark.parametrize("deadline_known_at_opt_in", [True, False])
def test_keyless_authenticated_download_preserves_consumption_evidence(local, monkeypatch, deadline_known_at_opt_in):
    store = local.port.store
    owner, path = scope(store), store.path
    deadlines = {"command:command-one": START + 7 * DAY}
    store.scrub_replica_bodies(owner_scope=owner,
                              source_deadlines=deadlines if deadline_known_at_opt_in else {},
                              now=START, limit=50)
    try:
        receive_command(local)
    except AssertionError:
        with sqlite3.connect(path) as db:
            print("DOWNLOAD_FIXTURE_DIAGNOSTIC", {
                "download": list(db.execute("SELECT seq,state,code FROM fg_download")),
                "messages": list(db.execute("SELECT kind,id,acked FROM tx_message")),
                "deadlines": list(db.execute("SELECT source,deadline,retired FROM replica_deadline")),
            })
        raise
    with sqlite3.connect(path) as db:
        before = {table: list(db.execute(f"SELECT * FROM {table}"))
                  for table in ("tx_source", "tx_cursor")}
        downloads = list(db.execute("SELECT seq,state,name,code,received_at FROM fg_download"))
    file_id = identity(path)
    local.port = store = None
    forbid_codec(monkeypatch)
    keyless(path, owner, file_id, deadlines, START + 8 * DAY)
    with sqlite3.connect(path) as db:
        for table, rows in before.items():
            assert list(db.execute(f"SELECT * FROM {table}")) == rows
        assert list(db.execute("SELECT seq,state,name,code,received_at FROM fg_download")) == downloads
        assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
        assert not any(r[0] for r in db.execute("SELECT blob FROM fg_download")), \
            "authenticated downloaded ciphertext has no keyless retirement path"


def test_keyless_receiver_keeps_unknown_without_body(local, monkeypatch):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding,
                            clock=lambda: START)
    owner, path = scope(ledger), ledger.path
    deadlines = {"command:command-one": START + 7 * DAY}
    ledger.scrub_replica_bodies(owner_scope=owner, source_deadlines=deadlines, now=START, limit=50)
    assert ledger.execute(command(local), lambda _: {"status": "unknown", "evidence": "synthetic"})["status"] == "unknown"
    with sqlite3.connect(path) as db:
        before = list(db.execute("SELECT command_id,fingerprint,status FROM rx_command"))
    file_id = identity(path)
    local.port = ledger = None
    forbid_codec(monkeypatch)
    keyless(path, owner, file_id, deadlines, START + 8 * DAY)
    with sqlite3.connect(path) as db:
        assert list(db.execute("SELECT command_id,fingerprint,status FROM rx_command")) == before
        assert BODY not in db.execute("SELECT command_json FROM rx_command").fetchone()[0], \
            "UNKNOWN execution proof still embeds expired command text"


def test_unopted_legacy_body_is_not_claimed_by_keyless_deadline_argument(local, monkeypatch):
    local.port.publish_event(event())
    path, owner = local.port.store.path, scope(local.port.store)
    file_id = identity(path)
    with sqlite3.connect(path) as db:
        before = list(db.execute("SELECT blob FROM tx_packet"))
        plaintext = list(db.execute("SELECT data FROM tx_event"))
    local.port = None
    forbid_codec(monkeypatch)
    keyless(path, owner, file_id, {"event:event-one": START + DAY}, START + 31 * DAY)
    with sqlite3.connect(path) as db:
        assert list(db.execute("SELECT blob FROM tx_packet")) == before
        assert list(db.execute("SELECT data FROM tx_event")) == plaintext
