"""A2 independent extension: durable staging, expiry and fingerprint boundaries."""
import json

import pytest

from relay.gateway_paths import CONTRACT
from relay.protocol import ProtocolError, envelope
from server.receiver_ledger import ReceiverLedger
from test_institution_path_contract import pair
from test_manifest_recovery_20261102 import manifest, sources


@pytest.mark.parametrize("role", ["collector", "service"])
def test_staged_expired_manifest_is_retired_without_blocking_next(tmp_path, role):
    wire, _, service, collector = pair(tmp_path)
    sender, receiver = (service, collector) if role == "collector" else (collector, service)
    data = envelope(sender.binding, "manifest", {"contract": CONTRACT, "op": "sync_contacts"},
                    message_id="expired", created_at=wire.now, expires_at=wire.now + 1)
    sender.outbound.upload("expired.bin", sender.codec.pack(data))
    receiver._receive_one()
    receiver._stage_downloads()
    wire.now += 120
    manifest(sender, "current", op="sync_contacts")
    receiver._receive_one()
    receiver._stage_downloads()
    seen = []
    receiver.manifest_handler = lambda data: seen.append(data["message_id"])
    receiver.poll(control_intake=role == "collector")
    assert seen == ["current"]
    retired = next(row for row in sources(receiver) if row["id"] == "expired")
    assert retired["acked"] == 1 and retired["reason"]


@pytest.mark.parametrize("original_acked", [False, True])
def test_same_id_conflict_cannot_ack_different_fingerprint(tmp_path, original_acked):
    wire, _, sender, receiver = pair(tmp_path)
    manifest(sender, "same", op="sync_contacts", organization=False)
    receiver._receive_one()
    receiver._stage_downloads()
    original = receiver.store.pending(receiver.stream)[0]
    good_fingerprint = receiver._fingerprint(original["envelope"])
    if original_acked:
        receiver.ack(original["source_token"])
    bad = envelope(sender.binding, "manifest", {"contract": CONTRACT, "op": "sync_contacts", "organization": True},
                   message_id="same", created_at=wire.now, expires_at=wire.now + 600)
    sender.outbound.upload("conflict.bin", sender.codec.pack(bad))
    receiver._receive_one()
    receiver._stage_downloads()
    with receiver.store.db() as db:
        stored = db.execute("SELECT data,acked FROM tx_message WHERE id='same'").fetchone()
        assert json.loads(stored["data"])["payload"]["organization"] is False
        assert bool(stored["acked"]) is original_acked
        ack = db.execute("SELECT fingerprint FROM ip_ack WHERE scope=? AND id='same'", (receiver.store.scope,)).fetchone()
        assert ack is None or ack[0] == good_fingerprint, "conflicting bytes were acknowledged as consumed"
        assert db.execute("SELECT state FROM fg_download WHERE name='conflict.bin'").fetchone()[0] == "QUARANTINED"


def test_unknown_authenticated_validation_failure_is_not_destroyed(tmp_path, monkeypatch):
    _, _, sender, receiver = pair(tmp_path)
    manifest(sender, "retry", op="sync_contacts")
    receiver._receive_one()
    original = receiver.codec._validate

    def unsupported(*args, **kwargs):
        raise ProtocolError("NEW_VALIDATION_BACKEND_UNAVAILABLE")

    monkeypatch.setattr(receiver.codec, "_validate", unsupported)
    try:
        receiver._stage_downloads()
    except ProtocolError:
        pass
    with receiver.store.db() as db:
        assert db.execute("SELECT state FROM fg_download WHERE blob IS NOT NULL").fetchone()[0] == "STORED"
    monkeypatch.setattr(receiver.codec, "_validate", original)
    receiver._stage_downloads()
    assert receiver.store.pending(receiver.stream)[0]["envelope"]["message_id"] == "retry"


def test_duplicate_retired_manifest_is_not_reexecuted_but_can_reack_same_bytes(tmp_path):
    _, _, sender, receiver = pair(tmp_path)
    calls = []

    def retired(data):
        calls.append(data["message_id"])
        raise ProtocolError("CONTEXT_SUPERSEDED")

    receiver.manifest_handler = retired
    manifest(sender, "old", op="activate_context", context_id="retired", context_version=1)
    with sender.store.db() as db:
        blob = bytes(db.execute("SELECT blob FROM ip_delivery WHERE id='old'").fetchone()[0])
    receiver.poll(control_intake=True)
    sender.outbound.upload("duplicate.bin", blob)
    receiver.poll(control_intake=True)
    assert calls == ["old"]
    assert all(row["acked"] for row in sources(receiver))


@pytest.mark.parametrize("context,version", [("bad", 0), ("bad", -1), ("bad", True),
                                            ("bad", "123"), ("bad", 1.5), ("../bad", 1)])
def test_immutable_context_shape_errors_do_not_become_infinite_retry(tmp_path, context, version):
    _, _, sender, receiver = pair(tmp_path)
    ledger = ReceiverLedger(tmp_path / "ledger.db", receiver.binding, clock=receiver.clock)
    seen = []

    def handle(data):
        if data["payload"]["op"] == "activate_context":
            ledger.activate_context(data["payload"]["context_id"], data["payload"]["context_version"])
        seen.append(data["message_id"])

    receiver.manifest_handler = handle
    manifest(sender, "malformed", op="activate_context", context_id=context, context_version=version)
    manifest(sender, "valid-after-shape", op="sync_contacts")
    receiver.poll(control_intake=True)
    assert seen == ["valid-after-shape"]
    rejected = next(row for row in sources(receiver) if row["id"] == "malformed")
    assert rejected["acked"] == 1 and rejected["reason"]
    with ledger._db() as db:
        assert db.execute("SELECT COUNT(*) FROM rx_context").fetchone()[0] == 0
