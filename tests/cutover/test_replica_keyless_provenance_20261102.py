"""Independent reverse-atomicity and row-specific provenance gates for B6.

All writers/readers are real; temporary SQLite triggers fail provenance writes.
No production erasure method or state machine is replaced.
"""
import json
import sqlite3

import pytest

from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ReceiverLedger
from server.transports import scrub_retained_replicas
from test_collector_replica_retention_20261102 import local, event, command, START, DAY, BODY
from test_collector_replica_retention_boundaries_20261102 import scope, snapshot
from test_replica_keyless_retention_20261102 import identity, forbid_codec


def opt_in(obj, deadlines):
    return obj.scrub_replica_bodies(owner_scope=scope(obj), source_deadlines=deadlines,
                                   now=START, limit=50)


def offline_args(obj, deadlines):
    return dict(path=obj.path, owner_scope=scope(obj), file_identity=identity(obj.path),
                source_deadlines=deadlines, now=START + 31 * DAY, limit=50)


def fail_provenance(db, table):
    # Fixed test inputs only; a real AFTER INSERT failure must undo its own row
    # and every preceding write in the body's transaction.
    assert table in {"tx_packet", "tx_message", "fg_download"}
    db.execute("CREATE TRIGGER fail_provenance AFTER INSERT ON replica_provenance "
               f"WHEN NEW.table_name='{table}' "
               "BEGIN SELECT RAISE(ABORT,'synthetic-provenance-insert-failure'); END")


def test_packet_provenance_insert_failure_rolls_back_new_packet_and_all_metadata(local):
    store = local.port.store
    opt_in(store, {"event:event-one": START + 30 * DAY})
    data = local.port._event_envelope(event())
    with store.db() as db:
        fail_provenance(db, "tx_packet")
    before = snapshot(store.path)
    calls = list(local.gateway.calls)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-provenance-insert-failure"):
        store.packet("event-event-one", data, local.port.codec)
    assert snapshot(store.path) == before, "packet may not survive failed provenance commit"
    assert local.gateway.calls == calls and not local.gateway.queues["up.invalid"]
    with store.db() as db:
        db.execute("DROP TRIGGER fail_provenance")
    blob = store.packet("event-event-one", data, local.port.codec)
    assert local.port.codec.unpack(blob)["payload"]["text"] == BODY
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tx_packet").fetchone()[0] == 1
        assert db.execute("SELECT table_name,source FROM replica_provenance").fetchall()[0][:] == ("tx_packet", "event:event-one")


@pytest.mark.parametrize("proof_table", ["tx_message", "fg_download"])
def test_authenticated_download_provenance_failure_rolls_back_stage_but_retains_durable_download(local, proof_table):
    store = local.port.store
    opt_in(store, {"command:command-one": START + 7 * DAY})
    service = InstitutionTransport(local.binding, local.gateway.client("up"),
        local.gateway.client("down"), store.path.with_name("service.db"), role="service",
        institution_owner=local.keys.owner_id, clock=lambda: local.now[0])
    service.online_guard = lambda: True
    assert service.send(command(local))["status"] == "accepted"
    # The destructive gateway receive is durably complete before authenticated
    # business staging. Failure must retain STORED bytes for a safe local retry.
    assert local.port._receive_one() is not None
    assert local.gateway.queues["down.invalid"] == []
    with store.db() as db:
        assert db.execute("SELECT state FROM fg_download").fetchone()[0] == "STORED"
        fail_provenance(db, proof_table)
    before, calls = snapshot(store.path), list(local.gateway.calls)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-provenance-insert-failure"):
        local.port.poll()
    assert snapshot(store.path) == before, "failed authenticated stage left partial source/cursor/message/proof"
    assert local.gateway.calls == calls, "local staging failure must not consume another download"
    with store.db() as db:
        db.execute("DROP TRIGGER fail_provenance")
    received = local.port.poll()
    assert len(received) == 1 and received[0]["envelope"]["payload"]["text"] == BODY
    assert local.gateway.calls == calls
    with store.db() as db:
        assert db.execute("SELECT state FROM fg_download").fetchone()[0] == "STAGED"
        assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
        proofs = list(db.execute("SELECT table_name,source FROM replica_provenance ORDER BY table_name"))
    assert [tuple(row) for row in proofs] == [("fg_download", "command:command-one"), ("tx_message", "command:command-one")]


def prepared_publication(local):
    store = local.port.store
    deadlines = {"event:event-one": START + 30 * DAY}
    opt_in(store, deadlines)
    local.port.publish_event(event())
    return offline_args(store, deadlines)


def test_missing_exact_plaintext_proof_is_not_recovered_from_adjacent_packet_identity(local, monkeypatch):
    args = prepared_publication(local)
    with sqlite3.connect(args["path"]) as db:
        db.execute("DELETE FROM replica_provenance WHERE table_name='tx_event'")
        before = list(db.execute("SELECT * FROM tx_event"))
    control = snapshot(args["path"], controls=True)
    local.port = None
    forbid_codec(monkeypatch)
    counts = scrub_retained_replicas(**args)
    assert counts["unverified"] >= 1 and counts["scrubbed"] == 2
    with sqlite3.connect(args["path"]) as db:
        assert list(db.execute("SELECT * FROM tx_event")) == before
        assert db.execute("SELECT COUNT(*) FROM replica_provenance WHERE table_name='tx_event'").fetchone()[0] == 0
    assert snapshot(args["path"], controls=True) == control


@pytest.mark.parametrize("kind", ["publication", "receiver"])
def test_changed_plaintext_digest_is_not_erased_using_stale_source_proof(local, monkeypatch, kind):
    if kind == "publication":
        args = prepared_publication(local)
        table, column = "tx_event", "data"
    else:
        ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding, clock=lambda: START)
        deadlines = {"command:command-one": START + 7 * DAY}
        opt_in(ledger, deadlines)
        ledger.execute(command(local), lambda _: {"status": "unknown", "evidence": "synthetic-unknown"})
        args = offline_args(ledger, deadlines)
        table, column = "rx_command", "command_json"
    with sqlite3.connect(args["path"]) as db:
        body = json.loads(db.execute(f"SELECT {column} FROM {table}").fetchone()[0])
        body["text"] = "synthetic-replaced-unproven-plaintext"
        db.execute(f"UPDATE {table} SET {column}=?", (json.dumps(body),))
        before = list(db.execute(f"SELECT * FROM {table}"))
        proof = list(db.execute("SELECT * FROM replica_provenance WHERE table_name=?", (table,)))
        assert proof
    control = snapshot(args["path"], controls=True)
    local.port = None
    forbid_codec(monkeypatch)
    result = scrub_retained_replicas(**args)
    assert result["unverified"] >= 1
    with sqlite3.connect(args["path"]) as db:
        assert list(db.execute(f"SELECT * FROM {table}")) == before
        assert list(db.execute("SELECT * FROM replica_provenance WHERE table_name=?", (table,))) == proof
    assert snapshot(args["path"], controls=True) == control


def test_persisted_policy_without_provenance_table_does_not_claim_old_root(local, monkeypatch):
    args = prepared_publication(local)
    with sqlite3.connect(args["path"]) as db:
        db.execute("DROP TABLE replica_provenance")
    before = snapshot(args["path"])
    raw = args["path"].read_bytes()
    local.port = None
    forbid_codec(monkeypatch)
    result = scrub_retained_replicas(**args)
    assert result["scrubbed"] == 0 and result["unverified"] > 0
    assert snapshot(args["path"]) == before and args["path"].read_bytes() == raw


def test_identical_ciphertext_at_unproven_row_is_not_claimed_by_neighbor_digest(local, monkeypatch):
    args = prepared_publication(local)
    with sqlite3.connect(args["path"]) as db:
        # Represents a persisted historical copy without authenticated row proof.
        db.execute("INSERT INTO tx_packet(scope,id,fingerprint,blob,expires,replay) "
                   "SELECT scope,'historical-unproven-copy',fingerprint,blob,expires,replay FROM tx_packet")
        before = list(db.execute("SELECT * FROM tx_packet WHERE id='historical-unproven-copy'"))
        assert before
    control = snapshot(args["path"], controls=True)
    local.port = None
    forbid_codec(monkeypatch)
    result = scrub_retained_replicas(**args)
    assert result["scrubbed"] == 3 and result["unverified"] >= 1
    with sqlite3.connect(args["path"]) as db:
        assert list(db.execute("SELECT * FROM tx_packet WHERE id='historical-unproven-copy'")) == before
    assert snapshot(args["path"], controls=True) == control
