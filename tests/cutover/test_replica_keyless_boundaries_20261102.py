"""Cleanup-only ownership and bounded-erasure contracts; real local databases."""
import os
import sqlite3

import pytest

from relay.protocol import ProtocolError
from server import transports
from test_collector_replica_retention_20261102 import local, event, START, DAY, BODY
from test_collector_replica_retention_boundaries_20261102 import scope
from test_replica_keyless_retention_20261102 import identity, forbid_codec


def rows(path):
    with sqlite3.connect(path) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: list(db.execute('SELECT * FROM "' + table.replace('"', '""') + '" ORDER BY rowid'))
                for table in tables}


def test_failed_packet_storage_leaves_no_partial_publication_or_provenance(local):
    store = local.port.store
    store.scrub_replica_bodies(owner_scope=scope(store),
        source_deadlines={"event:event-one": START + 30 * DAY}, now=START, limit=50)
    data = local.port._event_envelope(event())
    with store.db() as db:
        db.execute("CREATE TRIGGER synthetic_packet_failure AFTER INSERT ON tx_packet "
                   "BEGIN SELECT RAISE(ABORT,'synthetic-packet-storage-failure'); END")
    before = rows(store.path)
    with pytest.raises(sqlite3.Error, match="synthetic-packet-storage-failure"):
        store.packet("event-event-one", data, local.port.codec)
    assert rows(store.path) == before
    assert not local.gateway.queues["up.invalid"]


def prepare(local):
    store = local.port.store
    owner, path = scope(store), store.path
    deadlines = {"event:event-one": START + 30 * DAY}
    store.scrub_replica_bodies(owner_scope=owner, source_deadlines=deadlines, now=START, limit=50)
    local.port.publish_event(event())
    local.port = None
    return dict(path=path, owner_scope=owner, file_identity=identity(path),
                source_deadlines=deadlines, now=START + 31 * DAY, limit=50)


@pytest.mark.parametrize("damage", ["owner", "scope", "inode", "fsid"])
def test_keyless_rejects_owner_or_file_identity_mismatch_without_writes(local, monkeypatch, damage):
    args = prepare(local)
    if damage in ("owner", "scope"):
        field = "owner_user_id" if damage == "owner" else "scope"
        args["owner_scope"] = {**args["owner_scope"], field: "synthetic-foreign"}
    else:
        args["file_identity"] = {**args["file_identity"], damage: args["file_identity"][damage] + 1}
    before = args["path"].read_bytes()
    forbid_codec(monkeypatch)
    with pytest.raises(ProtocolError):
        transports.scrub_retained_replicas(**args)
    assert args["path"].read_bytes() == before


@pytest.mark.parametrize("table", ["tx_packet", "ip_delivery"])
def test_keyless_does_not_erase_ciphertext_that_no_longer_matches_authenticated_provenance(local, monkeypatch, table):
    args = prepare(local)
    raw = b"synthetic-replaced-unverified-ciphertext"
    with sqlite3.connect(args["path"]) as db:
        db.execute(f"UPDATE {table} SET blob=?", (raw,))
    forbid_codec(monkeypatch)
    result = transports.scrub_retained_replicas(**args)
    with sqlite3.connect(args["path"]) as db:
        assert db.execute(f"SELECT blob FROM {table}").fetchone()[0] == raw
    assert result["unverified"] >= 1


def test_keyless_limit_bounds_actual_total_copies_and_repeated_calls_finish(local, monkeypatch):
    args = prepare(local)
    args["limit"] = 1
    forbid_codec(monkeypatch)
    total = 0
    for _ in range(3):
        result = transports.scrub_retained_replicas(**args)
        assert set(result) == {"scrubbed", "deferred", "unverified"}
        assert result["scrubbed"] == 1
        total += result["scrubbed"]
    assert total == 3
    with sqlite3.connect(args["path"]) as db:
        assert BODY not in db.execute("SELECT data FROM tx_event").fetchone()[0]
        for table in ("tx_packet", "ip_delivery"):
            assert not db.execute(f"SELECT blob FROM {table}").fetchone()[0]
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0


@pytest.mark.parametrize("alias_kind", ["symlink", "hardlink"])
def test_keyless_refuses_linked_database_without_touching_owned_bytes(local, monkeypatch, alias_kind):
    args = prepare(local)
    original = args["path"]
    alias = original.with_name("synthetic-db-alias")
    if alias_kind == "symlink":
        alias.symlink_to(original)
        args["path"] = alias
    else:
        os.link(original, alias)
    before = original.read_bytes()
    forbid_codec(monkeypatch)
    with pytest.raises(ProtocolError):
        transports.scrub_retained_replicas(**args)
    assert original.read_bytes() == before
