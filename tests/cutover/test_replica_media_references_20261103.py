"""Locked B6 media refs: manifest/chunk gates plus one compound-inline gate.

One structure gate reports the absent API. Other cases exercise legacy real
writers/readers if the interface is not implemented yet; no ref state or
erasure algorithm is fabricated by the test.
"""
import base64
import hashlib
import inspect
import json
import sqlite3

import pytest

from relay.file_gateway import FileGatewayError
from relay.gateway_paths import CONTRACT
from relay.protocol import ProtocolError, digest
from server import transports
from tests.cutover.test_collector_replica_retention_20261102 import local, event, START, DAY, BODY
from tests.cutover.test_collector_replica_retention_boundaries_20261102 import scope, snapshot
from tests.cutover.test_replica_keyless_retention_20261102 import identity

RAW = b"synthetic-fixed-media-generation"
SHA = hashlib.sha256(RAW).hexdigest()
TARGET = "media-" + SHA + "-0"


def chunk():
    return {"contract": CONTRACT, "op": "media_chunk", "sha256": SHA, "size": len(RAW),
            "position": 0, "chunks": 1, "data": base64.b64encode(RAW).decode("ascii")}


def reference(source="event:source-one", *, ready_day=0, media_days=7):
    return {"source": source, "target_kind": "manifest", "target_id": TARGET,
            "media_id": 7, "first_seen_ms": START * 1000,
            "ready_ms": (START + ready_day * DAY) * 1000, "sha256": SHA,
            "media_deadline_ms": (START + (ready_day + media_days) * DAY) * 1000}


def ref_id(local, ref):
    return "mr-" + digest([local.port.store.scope, local.binding.owner_user_id,
        *(ref[k] for k in ("source", "target_kind", "target_id", "media_id", "first_seen_ms", "ready_ms", "sha256"))])


def register(local, refs):
    hook = getattr(transports, "register_retained_media_refs", None)
    if callable(hook):
        return hook(path=local.port.store.path, owner_scope=scope(local.port.store),
            file_identity=identity(local.port.store.path), references=refs, now=local.now[0])
    # No fallback row, fake live result, or synthetic cleanup is installed.
    return None


def source(local, name="source-one", *, deadline_day=30):
    local.port.store.scrub_replica_bodies(owner_scope=scope(local.port.store),
        source_deadlines={}, now=local.now[0], limit=100)
    transports.register_retained_deadlines(path=local.port.store.path,
        owner_scope=scope(local.port.store), file_identity=identity(local.port.store.path),
        source_deadlines={"event:" + name: START + deadline_day * DAY}, now=local.now[0])
    local.port.queue_event(event(event_id=name, ext_msg_id=name, occurred_at=local.now[0]))


def publish(local, refs):
    kwargs = {"message_id": TARGET}
    if "retained_media_refs" in inspect.signature(local.port.publish_manifest).parameters:
        kwargs["retained_media_refs"] = tuple(ref_id(local, ref) for ref in refs)
    return local.port.publish_manifest(chunk(), **kwargs)


def clean(local):
    before = list(local.gateway.calls)
    result = transports.scrub_retained_replicas(path=local.port.store.path,
        owner_scope=scope(local.port.store), file_identity=identity(local.port.store.path),
        source_deadlines={}, now=local.now[0], limit=100)
    assert local.gateway.calls == before
    return result


def blobs(local):
    with local.port.store.db() as db:
        return {table: db.execute(f"SELECT blob FROM {table} WHERE id=?", (TARGET,)).fetchone()[0]
                for table in ("tx_packet", "ip_delivery")}


def controls(local):
    # Explicit old business controls, not a wildcard over evolving media tables.
    projections = {
        "tx_packet": "scope,id,fingerprint,replay",
        "ip_delivery": "scope,id,kind,fingerprint,first_at,last_at,attempts,acked",
        "tx_event": "scope,id,seq,original_hash,uploaded,replay",
        "tx_event_route": "*", "tx_outbox": "*", "fg_upload": "*",
        "tx_source": "*", "tx_cursor": "*", "fg_identity": "*",
    }
    with local.port.store.db() as db:
        return {table: [tuple(r) for r in db.execute(f"SELECT {columns} FROM {table} ORDER BY rowid")]
                for table, columns in projections.items()}


def assert_source_unchanged(local, before):
    with local.port.store.db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM replica_deadline WHERE source LIKE 'event:%' ORDER BY source")] == before
        assert BODY in db.execute("SELECT data FROM tx_event WHERE id='source-one'").fetchone()[0]


def source_deadlines(local):
    with local.port.store.db() as db:
        return [tuple(r) for r in db.execute("SELECT * FROM replica_deadline WHERE source LIKE 'event:%' ORDER BY source")]


def test_locked_registration_api_and_local_kwargs_validate_an_atomic_source_backed_batch(local):
    assert callable(getattr(transports, "register_retained_media_refs", None)), "missing locked local media-ref API"
    assert "retained_media_refs" in inspect.signature(local.port.publish_manifest).parameters
    assert "retained_media_refs" in inspect.signature(local.port.store.packet).parameters
    source(local)
    source(local, "source-two", deadline_day=3)
    refs = [reference("event:source-two"), reference()]
    before_source = source_deadlines(local)
    result = register(local, refs)
    assert result == [{"reference_id": ref_id(local, refs[0]), "live": True,
                       "effective_deadline_s": START + 3 * DAY},
                      {"reference_id": ref_id(local, refs[1]), "live": True,
                       "effective_deadline_s": (refs[1]["media_deadline_ms"] + 1) / 1000}]
    assert_source_unchanged(local, before_source)
    before = snapshot(local.port.store.path)
    with pytest.raises(ProtocolError):
        register(local, [{**reference(), "media_id": 8}, reference("event:unregistered-source")])
    assert snapshot(local.port.store.path) == before, "missing source must reject the whole registration batch"


def test_media_seven_days_expires_while_original_thirty_day_source_stays_live(local):
    source(local)
    refs = [reference()]
    register(local, refs)
    publish(local, refs)
    before, deadlines = controls(local), source_deadlines(local)
    local.now[0] = START + 8 * DAY
    clean(local)
    assert controls(local) == before
    assert_source_unchanged(local, deadlines)
    assert all(not value for value in blobs(local).values()), "media bytes outlived ready_ms+7d while source remains valid"


@pytest.mark.parametrize("day,keep", [(8, True), (14, False)])
def test_fixed_chunk_is_kept_for_any_live_reference_and_erased_only_after_all_retire(local, day, keep):
    source(local)
    first = reference()
    register(local, [first])
    publish(local, [first])
    local.now[0] = START + 6 * DAY
    source(local, "source-two", deadline_day=36)
    second = reference("event:source-two", ready_day=6)
    register(local, [second])
    before = controls(local)
    local.now[0] = START + day * DAY
    clean(local)
    assert controls(local) == before
    assert all(bool(value) == keep for value in blobs(local).values()), "fixed chunk must follow the complete live-reference set"


def test_new_source_cannot_extend_old_acquisition_by_supplying_a_later_deadline(local):
    source(local)
    first = reference()
    register(local, [first])
    publish(local, [first])
    local.now[0] = START + 6 * DAY
    source(local, "source-two", deadline_day=36)
    # Same media_id/first_seen/ready_ms/sha: no new acquisition took place.
    register(local, [reference("event:source-two", media_days=14)])
    local.now[0] = START + 8 * DAY
    clean(local)
    assert all(not value for value in blobs(local).values()), "new source extended the shared old acquisition generation"


def test_retired_ref_and_old_acquisition_cannot_republish_a_stale_snapshot(local):
    source(local)
    old = reference()
    register(local, [old])
    publish(local, [old])
    local.now[0] = START + 8 * DAY
    clean(local)
    before, calls = controls(local), list(local.gateway.calls)
    retired = register(local, [{**old, "media_deadline_ms": (START + 40 * DAY) * 1000}])
    if retired is not None:
        assert retired[0]["reference_id"] == ref_id(local, old) and retired[0]["live"] is False
    try:
        publish(local, [old])
    except ProtocolError:
        pass  # An explicit typed rejection or a silent no-publication is valid.
    assert local.gateway.calls == calls, "retired ref replay uploaded a newly signed copy"
    assert controls(local) == before


def expired_unknown_chunk(local, acked):
    source(local)
    old = reference()
    register(local, [old])
    local.gateway.lose_upload = True
    with pytest.raises(FileGatewayError):
        publish(local, [old])
    local.gateway.lose_upload = False
    with local.port.store.db() as db:
        assert db.execute("SELECT state FROM fg_upload").fetchone()[0] == "UNKNOWN"
        fp = db.execute("SELECT fingerprint FROM ip_delivery WHERE id=?", (TARGET,)).fetchone()[0]
    if acked:
        local.port._accept_ack({"items": [{"id": TARGET, "fingerprint": fp}]})
    local.now[0] = START + 8 * DAY
    before = controls(local)
    clean(local)
    assert controls(local) == before
    assert all(not value for value in blobs(local).values()), "precondition: old generation must actually retire before rematerialization"
    return before, source_deadlines(local)


@pytest.mark.parametrize("acked", [False, True])
def test_new_acquisition_same_source_rematerializes_ack0_or_ack1_without_control_changes_or_send(local, acked):
    before, deadlines = expired_unknown_chunk(local, acked)
    local.now[0] = START + 9 * DAY
    new = reference(ready_day=9)
    register(local, [new])
    calls = list(local.gateway.calls)
    publish(local, [new])
    assert all(blobs(local).values()), "new legitimate generation did not restore both local ciphertext replicas"
    assert controls(local) == before, "rematerialization changed ACK/seq/fingerprint/timing/replay/UNKNOWN"
    assert local.gateway.calls == calls, "local rematerialization must not upload, including an already ACKed target"
    assert_source_unchanged(local, deadlines)
    with local.port.store.db() as db:
        blob = db.execute("SELECT blob FROM tx_packet WHERE id=?", (TARGET,)).fetchone()[0]
    wire = local.port.codec.unpack(bytes(blob))
    assert wire["message_id"] == TARGET and wire["payload"] == chunk()
    assert "retained_media_refs" not in wire and "retained_media_refs" not in wire["payload"]


def test_local_rematerialization_failure_rolls_back_both_bodies_and_provenance(local):
    expired_unknown_chunk(local, False)
    local.now[0] = START + 9 * DAY
    new = reference(ready_day=9)
    register(local, [new])
    with local.port.store.db() as db:
        db.execute("CREATE TRIGGER synthetic_restore_failure AFTER UPDATE OF blob ON ip_delivery "
                   "WHEN OLD.blob IS NULL BEGIN SELECT RAISE(ABORT,'synthetic-media-restore-failure'); END")
    before, calls = snapshot(local.port.store.path), list(local.gateway.calls)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-media-restore-failure"):
        publish(local, [new])
    assert snapshot(local.port.store.path) == before
    assert local.gateway.calls == calls


def test_reference_registration_does_not_authorize_a_bad_authenticated_body_digest(local):
    source(local)
    refs = [reference()]
    register(local, refs)
    publish(local, refs)
    bad = b"synthetic-unverified-replaced-body"
    with local.port.store.db() as db:
        db.execute("UPDATE ip_delivery SET blob=? WHERE id=?", (bad, TARGET))
        original_proof = [tuple(r) for r in db.execute("SELECT * FROM replica_provenance WHERE table_name='ip_delivery'")]
    local.now[0] = START + 8 * DAY
    register(local, refs)
    counts = clean(local)
    assert counts["unverified"] >= 1
    assert blobs(local)["ip_delivery"] == bad, "ref relation was mistaken for authenticated provenance"
    with local.port.store.db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM replica_provenance WHERE table_name='ip_delivery'")] == original_proof


def test_inline_original_packet_needs_every_media_generation_before_local_recovery(local):
    raws = (RAW, b"synthetic-second-inline-resource")
    hashes = [hashlib.sha256(raw).hexdigest() for raw in raws]
    target = "inline-original"
    local.port.store.scrub_replica_bodies(owner_scope=scope(local.port.store),
        source_deadlines={"event:" + target: START + 30 * DAY}, now=START, limit=100)
    original = event(event_id=target, attachments=[{
        "name": f"image-{i}.png", "sha256": sha, "size": len(raw), "mime": "image/png",
        "content_base64": base64.b64encode(raw).decode("ascii")}
        for i, (raw, sha) in enumerate(zip(raws, hashes))])
    refs = [{**reference("event:" + target), "target_kind": "event", "target_id": target,
             "media_id": 7 + i, "sha256": sha} for i, sha in enumerate(hashes)]
    local.port.queue_event(original)
    register(local, refs)
    local.port.flush_events()
    with local.port.store.db() as db:
        original_snapshot = json.loads(db.execute("SELECT data FROM tx_event WHERE id=?", (target,)).fetchone()[0])
        original_proof = tuple(db.execute("SELECT seq,original_hash FROM tx_event WHERE id=?", (target,)).fetchone())
    local.now[0] = START + 8 * DAY
    clean(local)
    def packet_blob():
        with local.port.store.db() as db:
            return db.execute("SELECT blob FROM tx_packet WHERE id=?", ("event-" + target,)).fetchone()[0]
    assert not packet_blob(), "precondition: compound inline ciphertext must retire when any required media expires"
    before, calls = controls(local), list(local.gateway.calls)
    local.now[0] = START + 9 * DAY
    fresh = [{**ref, "ready_ms": local.now[0] * 1000,
              "media_deadline_ms": (local.now[0] + 7 * DAY) * 1000} for ref in refs]
    register(local, fresh[:1])
    data = local.port._event_envelope(original_snapshot)
    def materialize(selected):
        kwargs = {}
        if "retained_media_refs" in inspect.signature(local.port.store.packet).parameters:
            kwargs["retained_media_refs"] = tuple(ref_id(local, ref) for ref in selected)
        return local.port.store.packet("event-" + target, data, local.port.codec, **kwargs)
    try:
        materialize(fresh[:1])
    except ProtocolError:
        pass
    assert not packet_blob(), "one restored attachment must not authorize the entire immutable compound packet"
    assert controls(local) == before and local.gateway.calls == calls
    register(local, fresh[1:])
    materialize(fresh)
    assert packet_blob(), "all verified original media bytes must restore the same packet locally"
    assert controls(local) == before and local.gateway.calls == calls
    with local.port.store.db() as db:
        assert json.loads(db.execute("SELECT data FROM tx_event WHERE id=?", (target,)).fetchone()[0]) == original_snapshot
        assert tuple(db.execute("SELECT seq,original_hash FROM tx_event WHERE id=?", (target,)).fetchone()) == original_proof
        assert db.execute("SELECT blob FROM ip_delivery WHERE id=?", (target,)).fetchone()[0]
    wire = local.port.codec.unpack(bytes(packet_blob()))
    assert wire["message_id"] == target and wire["payload"] == original_snapshot
