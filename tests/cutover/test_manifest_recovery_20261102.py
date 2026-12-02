"""R6-120 A2: authenticated poison isolation and retry barriers, offline only."""
from tests.tls_material import ready_collector
import sqlite3

import pytest

from relay.gateway_paths import CONTRACT
from relay.protocol import Codec, ProtocolError, envelope
from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ReceiverLedger
from test_institution_path_contract import pair


def manifest(sender, message_id, **payload):
    return sender.publish_manifest({"contract": CONTRACT, **payload}, message_id=message_id)


def sources(receiver):
    with receiver.store.db() as db:
        return [dict(row) for row in db.execute(
            "SELECT * FROM tx_source WHERE scope=? ORDER BY position", (receiver.store.scope,))]


def restarted(receiver):
    return ready_collector(InstitutionTransport(receiver.binding, receiver.inbound, receiver.outbound,
                                receiver.store.path, role=receiver.role,
                                institution_owner=receiver.institution_owner, clock=receiver.clock))


@pytest.mark.parametrize("bad_at", [0, 1, 2])
def test_retired_context_is_consumed_once_and_valid_contexts_progress(tmp_path, bad_at):
    _, _, sender, receiver = pair(tmp_path)
    ledger = ReceiverLedger(tmp_path / "ledger.db", receiver.binding, clock=receiver.clock)
    ledger.activate_context("current", 100)
    seen = []

    def handle(data):
        p = data["payload"]
        ledger.activate_context(p["context_id"], p["context_version"])
        seen.append(data["message_id"])

    receiver.manifest_handler = handle
    records = [("good-a", "current", 100), ("good-b", "next", 101)]
    records.insert(bad_at, ("retired", "old", 99))
    for mid, context, version in records:
        manifest(sender, mid, op="activate_context", context_id=context, context_version=version)
    receiver.poll(control_intake=True)
    assert seen == ["good-a", "good-b"]
    rows = sources(receiver)
    assert len(rows) == 3 and all(row["acked"] == 1 for row in rows)
    rejected = next(row for row in rows if row["id"] == "retired")
    assert rejected["reason"] == "CONTEXT_SUPERSEDED"
    assert receiver.store.cursor(receiver.stream, "v1") == max(row["position"] for row in rows)
    recovered = restarted(receiver)
    recovered.manifest_handler = lambda data: pytest.fail("consumed manifest replayed")
    assert recovered.poll(control_intake=True) == []


@pytest.mark.parametrize("items", [None, {}, [None], [{"id": "../bad", "fingerprint": "f" * 64}],
                                  [{"id": "bad", "fingerprint": "x"}],
                                  [{"id": "bad", "fingerprint": "z" * 64}]])
def test_invalid_ack_cannot_block_following_manifest(tmp_path, items):
    _, _, sender, receiver = pair(tmp_path)
    seen = []
    receiver.manifest_handler = lambda data: seen.append(data["message_id"])
    manifest(sender, "bad-ack", op="data_ack", items=items)
    manifest(sender, "valid", op="sync_contacts", organization=False)
    receiver.poll(control_intake=True)
    assert seen == ["valid"]
    row = next(row for row in sources(receiver) if row["id"] == "bad-ack")
    assert row["acked"] == 1 and row["reason"]


def test_ack_validation_rolls_back_entire_batch_not_partial_prefix(tmp_path):
    _, _, _, receiver = pair(tmp_path)
    with receiver.store.db() as db:
        db.execute("INSERT INTO ip_delivery VALUES(?,?,?,?,?,?,?,?,?)",
                   (receiver.store.scope, "valid", "receipt", "a" * 64, b"synthetic", 1, 1, 1, 0))
    with pytest.raises(ProtocolError):
        receiver._accept_ack({"items": [{"id": "valid", "fingerprint": "a" * 64}, None]})
    with receiver.store.db() as db:
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0


@pytest.mark.parametrize("failure", [ProtocolError("CONTEXT_ACCOUNT_NOT_READY"),
                                     ProtocolError("PATH_MANIFEST_HANDLER_UNAVAILABLE"),
                                     ProtocolError("UNKNOWN_FUTURE_PROTOCOL_ERROR"),
                                     sqlite3.OperationalError("synthetic lock"), OSError("synthetic IO")])
def test_transient_manifest_failure_keeps_control_barrier(tmp_path, failure):
    _, _, sender, receiver = pair(tmp_path)
    seen = []

    def handle(data):
        if data["message_id"] == "blocked":
            raise failure
        seen.append(data["message_id"])

    receiver.manifest_handler = handle
    manifest(sender, "blocked", op="activate_context", context_id="new", context_version=101)
    manifest(sender, "later", op="sync_contacts", organization=False)
    with pytest.raises(type(failure)):
        receiver.poll(control_intake=True)
    assert seen == []
    assert all(row["acked"] == 0 and not row["reason"] for row in sources(receiver))
    receiver.manifest_handler = lambda data: seen.append(data["message_id"])
    receiver.poll(control_intake=True)
    assert seen == ["blocked", "later"]


def test_missing_handler_is_retryable_after_process_restart(tmp_path):
    _, _, sender, receiver = pair(tmp_path)
    manifest(sender, "wait", op="sync_contacts", organization=False)
    with pytest.raises(ProtocolError):
        receiver.poll(control_intake=True)
    assert sources(receiver)[0]["acked"] == 0
    recovered = restarted(receiver)
    seen = []
    recovered.manifest_handler = lambda data: seen.append(data["message_id"])
    recovered.poll(control_intake=True)
    assert seen == ["wait"]


@pytest.mark.parametrize("abort_on", ["reason", "acked"])
def test_quarantine_record_and_consumption_commit_atomically(tmp_path, abort_on):
    _, _, sender, receiver = pair(tmp_path)
    manifest(sender, "bad", op="data_ack", items=[None])
    receiver._receive_one()
    receiver._stage_downloads()
    with receiver.store.db() as db:
        db.execute(f"CREATE TRIGGER reject_isolation BEFORE UPDATE OF {abort_on} ON tx_source "
                   "BEGIN SELECT RAISE(ABORT,'isolation_write_failed'); END")
    with pytest.raises(sqlite3.DatabaseError, match="isolation_write_failed"):
        receiver.poll(control_intake=True)
    assert sources(receiver)[0]["acked"] == 0 and not sources(receiver)[0]["reason"]
    assert receiver.store.cursor(receiver.stream, "v1") == 0
    with receiver.store.db() as db:
        assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
        db.execute("DROP TRIGGER reject_isolation")
    receiver.poll(control_intake=True)
    assert sources(receiver)[0]["acked"] == 1 and sources(receiver)[0]["reason"]


def test_future_authenticated_envelope_retries_without_losing_barrier(tmp_path):
    wire, _, sender, receiver = pair(tmp_path)
    future = wire.now + 120
    codec = Codec(receiver.binding, clock=lambda: future)
    data = envelope(receiver.binding, "manifest", {"contract": CONTRACT, "op": "sync_contacts"},
                    message_id="future", created_at=future, expires_at=future + 600)
    sender.outbound.upload("future.bin", codec.pack(data))
    manifest(sender, "later", op="sync_contacts")
    seen = []
    receiver.manifest_handler = lambda data: seen.append(data["message_id"])
    try:
        receiver.poll(control_intake=True)
    except ProtocolError:
        pass
    assert seen == [], "future control must not be bypassed"
    with receiver.store.db() as db:
        first = db.execute("SELECT state FROM fg_download WHERE name='future.bin'").fetchone()
        assert first[0] == "STORED", "authenticated future time is retryable"
    wire.now = future
    receiver.poll(control_intake=True)
    assert seen == ["future", "later"]


def test_context_version_ahead_of_clock_is_not_permanent_rejection(tmp_path):
    wire, _, sender, receiver = pair(tmp_path)
    ledger = ReceiverLedger(tmp_path / "ledger.db", receiver.binding, clock=receiver.clock)
    target_time = wire.now + 120
    manifest(sender, "future-context", op="activate_context", context_id="new",
             context_version=int(target_time * 1_000_000))

    def handle(data):
        p = data["payload"]
        ledger.activate_context(p["context_id"], p["context_version"])

    receiver.manifest_handler = handle
    with pytest.raises(ProtocolError):
        receiver.poll(control_intake=True)
    assert sources(receiver)[0]["acked"] == 0
    wire.now = target_time
    receiver.poll(control_intake=True)
    assert sources(receiver)[0]["acked"] == 1


def test_different_scope_delivery_and_unknown_native_state_remain_untouched(tmp_path):
    _, _, sender, receiver = pair(tmp_path)
    ledger = ReceiverLedger(tmp_path / "ledger.db", receiver.binding, clock=receiver.clock)
    with ledger._db() as db:
        db.execute("INSERT INTO rx_command VALUES(?,?,?,?,?,?,?)",
                   (ledger.scope, "unknown-command", "hash", "{}", "unknown", "no-evidence", 1))
    with receiver.store.db() as db:
        db.execute("INSERT INTO ip_delivery VALUES(?,?,?,?,?,?,?,?,?)",
                   ("neighbor", "valid", "receipt", "a" * 64, b"private", 1, 1, 1, 0))
    manifest(sender, "bad", op="data_ack", items=[None])
    receiver.poll(control_intake=True)
    with receiver.store.db() as db:
        assert tuple(db.execute("SELECT scope,acked,blob FROM ip_delivery").fetchone()) == (
            "neighbor", 0, b"private")
    with ledger._db() as db:
        assert tuple(db.execute("SELECT status,evidence FROM rx_command").fetchone()) == (
            "unknown", "no-evidence")
