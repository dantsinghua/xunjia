"""Metadata registration is not body disposal or native execution ownership."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event

import pytest

from relay.protocol import ProtocolError
from server import transports
from server.receiver_ledger import ReceiverLedger
from test_collector_replica_retention_20261102 import local, event, command, START, DAY
from test_collector_replica_retention_boundaries_20261102 import scope, snapshot
from test_replica_keyless_retention_20261102 import identity, forbid_codec


def register(path, owner, proof, deadlines, now):
    hook = getattr(transports, "register_retained_deadlines", None)
    if callable(hook):
        return hook(path=path, owner_scope=owner, file_identity=proof,
                    source_deadlines=deadlines, now=now)


def prepared(local, kind):
    if kind == "publication":
        target, source = local.port.store, "event:event-one"
    else:
        target = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding,
                                clock=lambda: local.now[0])
        source = "command:command-one"
    owner = scope(target)
    target.scrub_replica_bodies(owner_scope=owner,
        source_deadlines={source: START + 30 * DAY}, now=START, limit=50)
    if kind == "publication":
        local.port.publish_event(event())
    else:
        assert target.execute(command(local),
            lambda _: {"status": "unknown", "evidence": "synthetic-native-uncertainty"})["status"] == "unknown"
    return target, owner, source


def test_explicit_deadline_registration_entry_point_exists():
    assert callable(getattr(transports, "register_retained_deadlines", None))


@pytest.mark.parametrize("kind", ["publication", "receiver"])
def test_registration_only_tightens_deadline_without_touching_any_other_rows(local, monkeypatch, kind):
    target, owner, source = prepared(local, kind)
    before = snapshot(target.path)
    proof = identity(target.path)
    forbid_codec(monkeypatch)
    assert register(target.path, owner, proof, {source: START + 7 * DAY}, START + 8 * DAY) is None
    with sqlite3.connect(target.path) as db:
        assert db.execute("SELECT deadline,retired FROM replica_deadline WHERE source=?", (source,)).fetchone() == (START + 7 * DAY, 1)
    # A later retry/configuration must not reopen the retired source.
    register(target.path, owner, proof, {source: START + 30 * DAY}, START + 8 * DAY)
    after = snapshot(target.path)
    before.pop("replica_deadline")
    deadlines = after.pop("replica_deadline")
    assert any(row[2:] == (source, START + 7 * DAY, 1) for row in deadlines)
    assert after == before, "metadata registration altered body/control/provenance/scan rows"


@pytest.mark.parametrize("damage", ["owner", "inode"])
def test_registration_rejects_wrong_identity_before_any_write(local, monkeypatch, damage):
    target, owner, source = prepared(local, "publication")
    proof = identity(target.path)
    if damage == "owner":
        owner = {**owner, "owner_user_id": "synthetic-other-owner"}
    else:
        proof = {**proof, "inode": proof["inode"] + 1}
    before = target.path.read_bytes()
    forbid_codec(monkeypatch)
    with pytest.raises(ProtocolError):
        register(target.path, owner, proof, {source: START + DAY}, START + 8 * DAY)
    assert target.path.read_bytes() == before


def test_registration_cannot_create_opt_in_for_an_unregistered_legacy_ledger(local, monkeypatch):
    local.port.publish_event(event())
    target, owner = local.port.store, scope(local.port.store)
    before = snapshot(target.path)
    proof = identity(target.path)
    forbid_codec(monkeypatch)
    with pytest.raises(ProtocolError):
        register(target.path, owner, proof, {"event:event-one": START + DAY}, START + 8 * DAY)
    assert snapshot(target.path) == before


def test_registration_storage_failure_rolls_back_the_whole_deadline_batch(local, monkeypatch):
    target, owner, source = prepared(local, "publication")
    with target.db() as db:
        db.execute("CREATE TRIGGER synthetic_registration_failure AFTER UPDATE ON replica_deadline "
                   "BEGIN SELECT RAISE(ABORT,'synthetic-deadline-storage-failure'); END")
    before = snapshot(target.path)
    proof = identity(target.path)
    forbid_codec(monkeypatch)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-deadline-storage-failure"):
        register(target.path, owner, proof,
                 {"event:new-source": START + DAY, source: START + DAY}, START + 8 * DAY)
    assert snapshot(target.path) == before


def test_registration_does_not_wait_for_inflight_native_execution_owner(local, monkeypatch):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver-inflight.db"), local.binding,
                            clock=lambda: START)
    owner, proof = scope(ledger), identity(ledger.path)
    ledger.scrub_replica_bodies(owner_scope=owner, source_deadlines={}, now=START, limit=20)
    entered, metadata_done = Event(), Event()
    timed_out = []

    def native(_):
        entered.set()
        if not metadata_done.wait(2):
            timed_out.append(True)
            raise TimeoutError("synthetic-native-waited-for-metadata")
        return {"status": "sent", "evidence": "synthetic-confirmed-native"}

    forbid_codec(monkeypatch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(ledger.execute, command(local), native)
        try:
            assert entered.wait(5), "real ledger never admitted the synthetic native call"
            register(ledger.path, owner, proof,
                     {"event:loop-source": START + 7 * DAY}, START)
        finally:
            metadata_done.set()
        outcome = future.result(timeout=5)
    assert outcome["status"] == "sent" and timed_out == [], \
        "metadata registration waited behind the native execution owner lock"
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT deadline FROM replica_deadline WHERE source='event:loop-source'").fetchone() == (START + 7 * DAY,)
