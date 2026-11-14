"""Seven independent B6 media-recovery regressions; no product/test rewrites.

Each gate first proves a nonempty live path. Real Codec, _Store, transport,
ReceiverLedger and SQLite are used; only the pre-existing gateway is synthetic.
"""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from relay.protocol import Binding, Codec, ProtocolError, envelope
from server.transports import _Store, register_retained_media_refs, scrub_retained_replicas
from server.receiver_ledger import ReceiverLedger
from test_collector_replica_retention_20261102 import local, command, START

RAW = b"synthetic-recovery-original-media"
SHA = hashlib.sha256(RAW).hexdigest()


def owner(obj):
    b = obj.binding
    return dict(owner="qtrade-local", scope=obj.scope, owner_user_id=b.owner_user_id,
                account_uid=b.account_uid, workbench_id=b.workbench_id, channel=b.channel)


def file_id(obj):
    return dict(fsid=os.statvfs(obj.path).f_fsid, inode=obj.path.stat().st_ino)


def optin(obj, names, now=START):
    obj.scrub_replica_bodies(owner_scope=owner(obj),
        source_deadlines={"event:" + name: START + 600 for name in names}, now=now, limit=100)


def fact(name, *, media=True, **updates):
    return {"event_id": name, "peer_id": "synthetic-peer", "text": "original retained text",
        "direction": "in", "occurred_at": START, "ext_msg_id": "native-" + name,
        "attachments": [{"sha256": SHA, "size": len(RAW), "mime": "image/png",
                         "content_base64": base64.b64encode(RAW).decode()}] if media else [], **updates}


def refs(obj, name, *, now=START, ready=START, sha=SHA, media_id=1, deadline=START+10):
    return register_retained_media_refs(path=obj.path, owner_scope=owner(obj), file_identity=file_id(obj),
        references=[dict(source="event:" + name, target_kind="event", target_id=name, media_id=media_id,
            first_seen_ms=START*1000, ready_ms=ready*1000, sha256=sha, media_deadline_ms=deadline*1000)], now=now)


def retire(obj, now, *, limit=100):
    return scrub_retained_replicas(path=obj.path, owner_scope=owner(obj), file_identity=file_id(obj),
                                   source_deadlines={}, now=now, limit=limit)


def authenticated(obj, value):
    wire = envelope(obj.binding, "event", value, message_id=value["event_id"], peer_id=value["peer_id"],
                    created_at=START, expires_at=START+500)
    return obj.codec.unpack(obj.codec.pack(wire))


def event_control(store, name):
    with store.db() as db:
        return tuple(db.execute("SELECT id,seq,original_hash,uploaded,replay FROM tx_event WHERE id=?", (name,)).fetchone())


def test_real_218_opted_inline_fixture_does_not_leak_expired_attachment_after_upgrade(tmp_path):
    fixture = Path(__file__).parent / "fixtures" / "media_218"
    manifest = json.loads((fixture / "manifest.json").read_text())
    sql = (fixture / "ledger.sql").read_bytes()
    assert hashlib.sha256(sql).hexdigest() == manifest["sql_sha256"]
    assert hashlib.sha256((fixture / "generate.py").read_bytes()).hexdigest() == manifest["generator_sha256"]
    assert manifest["wheel_sha256"] == "214b550a72ecdbc5c564352e9ad6d1f09a369d52e6560793d4a33457d7598c8d"
    assert manifest["synthetic_only"] and manifest["wheel_version"] == "2.2.18"
    path = tmp_path / "upgraded.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(sql.decode())
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "replica_media_body" not in tables and "replica_policy" in tables
        assert db.execute("SELECT COUNT(*) FROM replica_provenance").fetchone()[0] >= 3
    b = dict(manifest["binding"])
    binding = Binding(b["owner_user_id"], b["account_uid"], b["workbench_id"],
                      bytes.fromhex(b["seal_key_hex"]), bytes.fromhex(b["sign_key_hex"]), channel=b["channel"])
    clock = [START]
    store = _Store(path, binding, clock=lambda: clock[0])
    initial = store.pending(manifest["stream"], limit=1)
    assert len(initial) == 1 and len(initial[0]["envelope"]["payload"]["attachments"]) == 2
    refs(store, "legacy-inline", sha=manifest["hashes"][0], media_id=1)
    refs(store, "legacy-inline", sha=manifest["hashes"][1], media_id=2, deadline=START+100)
    with store.db() as db:
        control = tuple(db.execute("SELECT id,fingerprint,replay FROM tx_packet").fetchone())
        source = [tuple(r) for r in db.execute("SELECT * FROM tx_source")]
    clock[0] += 11
    retire(store, clock[0])
    pending = store.pending(manifest["stream"], limit=1)
    with store.db() as db:
        saved = json.loads(db.execute("SELECT data FROM tx_message").fetchone()[0])["payload"]
        blob = db.execute("SELECT blob FROM tx_packet").fetchone()[0]
        assert tuple(db.execute("SELECT id,fingerprint,replay FROM tx_packet").fetchone()) == control
        assert [tuple(r) for r in db.execute("SELECT * FROM tx_source")] == source
    assert saved["text"] == "legacy retained text"
    observed = dict(packet_retained=bool(blob), pending=len(pending),
                    expired_inline=bool(saved["attachments"][0].get("content_base64")))
    assert observed == dict(packet_retained=False, pending=0, expired_inline=False), observed


def test_real_replay_flag_survives_local_restore_and_next_replay(local):
    port, store = local.port, local.port.store
    optin(store, ["replayed"]); refs(store, "replayed")
    assert port.queue_event(fact("replayed")) == 1
    assert port.queue_replay(1, 1) == [1]
    assert port.flush_events(limit=1) == 1
    before_wire = port.codec.unpack(local.gateway.queues["up.invalid"][-1][1])
    assert before_wire["transport_replay"] is True
    with store.db() as db:
        original = json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])
        proof = tuple(db.execute("SELECT id,fingerprint,replay FROM tx_packet").fetchone())
    control = event_control(store, "replayed")
    local.now[0] += 11
    retire(store, local.now[0])
    with store.db() as db:
        assert db.execute("SELECT blob FROM tx_packet").fetchone()[0] is None
    selected = refs(store, "replayed", now=local.now[0], ready=local.now[0], deadline=START+200)
    calls = list(local.gateway.calls)
    restored = store.packet("event-replayed", authenticated(store, original), port.codec,
        retained_media_refs=tuple(r["reference_id"] for r in selected))
    assert local.gateway.calls == calls
    assert event_control(store, "replayed") == control
    with store.db() as db:
        assert tuple(db.execute("SELECT id,fingerprint,replay FROM tx_packet").fetchone()) == proof
    restored_flag = port.codec.unpack(restored).get("transport_replay", False)
    assert port.queue_replay(1, 1) == [1]
    assert port.flush_events(limit=1) == 1
    replay_flag = port.codec.unpack(local.gateway.queues["up.invalid"][-1][1]).get("transport_replay", False)
    assert (proof[2], restored_flag, replay_flag) == (1, True, True)


def test_limit_one_partial_scrub_restores_event_even_when_packet_was_never_erased(local):
    port, store = local.port, local.port.store
    optin(store, ["partial"]); refs(store, "partial")
    assert port.queue_event(fact("partial")) == 1
    with store.db() as db:
        original = json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])
        packet = bytes(db.execute("SELECT blob FROM tx_packet").fetchone()[0])
    assert original["attachments"][0]["content_base64"]
    before = event_control(store, "partial")
    local.now[0] += 11
    assert retire(store, local.now[0], limit=1)["scrubbed"] == 1
    with store.db() as db:
        assert bytes(db.execute("SELECT blob FROM tx_packet").fetchone()[0]) == packet
        assert not json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])["attachments"][0].get("content_base64")
    selected = refs(store, "partial", now=local.now[0], ready=local.now[0], deadline=START+200)
    calls = list(local.gateway.calls)
    store.packet("event-partial", authenticated(store, original), port.codec,
                 retained_media_refs=tuple(r["reference_id"] for r in selected))
    assert local.gateway.calls == calls and event_control(store, "partial") == before
    with store.db() as db:
        restored = json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])
    assert restored == original, "partial cleanup must not make event restoration depend on packet NULL"
    assert port.flush_events(limit=1) == 1


def test_pending_limit_one_advances_past_media_retired_head_without_ack_forgery(local):
    store = local.port.store
    optin(store, ["old-head", "live-tail"]); refs(store, "old-head")
    for pos, value in enumerate((fact("old-head"), fact("live-tail", media=False)), 1):
        store.stage(local.port.stream, "v1", pos, authenticated(store, value))
    assert [r["envelope"]["message_id"] for r in store.pending(local.port.stream, limit=1)] == ["old-head"]
    with store.db() as db:
        controls = {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table}")] for table in ("tx_source", "tx_cursor")}
    local.now[0] += 11
    seen = []
    for _ in range(3):
        rows = store.pending(local.port.stream, limit=1)
        assert len(rows) <= 1
        seen.extend(r["envelope"]["message_id"] for r in rows)
    with store.db() as db:
        for table, before in controls.items():
            assert [tuple(r) for r in db.execute(f"SELECT * FROM {table}")] == before
        assert [r[0] for r in db.execute("SELECT acked FROM tx_message")] == [0, 0]
    assert [r["envelope"]["message_id"] for r in store.pending(local.port.stream, limit=2)] == ["live-tail"]
    assert "old-head" not in seen and "live-tail" in seen, "bounded pending starved a valid successor"


def test_flush_limit_one_advances_past_media_retired_head_without_marking_it_uploaded(local):
    port, store = local.port, local.port.store
    optin(store, ["old-head", "live-tail"]); refs(store, "old-head")
    assert port.queue_event(fact("old-head")) == 1
    assert port.queue_event(fact("live-tail", media=False)) == 2
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tx_event_route WHERE uploaded=0").fetchone()[0] == 2
        # Nonempty positive: both packets were authentically constructed.
        packets = list(db.execute("SELECT blob FROM tx_packet"))
        assert len(packets) == 2
        assert all(port.codec.unpack(bytes(r[0]))["kind"] == "event" for r in packets)
    local.now[0] += 11
    counts = [port.flush_events(limit=1) for _ in range(3)]
    assert all(n <= 1 for n in counts)
    sent = [port.codec.unpack(blob)["message_id"] for _, blob in local.gateway.queues["up.invalid"]]
    with store.db() as db:
        assert db.execute("SELECT uploaded FROM tx_event_route WHERE id='old-head'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM tx_event").fetchone()[0] == 2
    assert sent == ["live-tail"], f"bounded flush did not progress: {counts}"


def test_same_authenticated_stage_retransmission_restores_original_inline_without_new_time_or_ack(local):
    store = local.port.store
    optin(store, ["incoming"]); refs(store, "incoming")
    data = authenticated(store, fact("incoming"))
    blob = store.codec.pack(data)
    store.stage(local.port.stream, "v1", 1, store.codec.unpack(blob))
    assert store.pending(local.port.stream, limit=1)[0]["envelope"] == data
    with store.db() as db:
        proof = tuple(db.execute("SELECT kind,id,fingerprint,acked FROM tx_message").fetchone())
        source_before = tuple(db.execute("SELECT * FROM tx_source WHERE position=1").fetchone())
    local.now[0] += 11
    retire(store, local.now[0])
    assert store.pending(local.port.stream, limit=1) == []
    refs(store, "incoming", now=local.now[0], ready=local.now[0], deadline=START+200)
    store.stage(local.port.stream, "v1", 2, store.codec.unpack(blob))
    with store.db() as db:
        restored = json.loads(db.execute("SELECT data FROM tx_message").fetchone()[0])
        assert tuple(db.execute("SELECT kind,id,fingerprint,acked FROM tx_message").fetchone()) == proof
        assert tuple(db.execute("SELECT * FROM tx_source WHERE position=1").fetchone()) == source_before
    assert restored == data, "same authenticated original packet remained a media-missing skeleton"
    assert store.pending(local.port.stream, limit=1)[0]["envelope"] == data


def test_receiver_same_original_fact_recovers_deferred_body_without_conflict_or_unknown_changes(local):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding, clock=lambda: local.now[0])
    optin(ledger, ["native-echo"]); refs(ledger, "native-echo")
    calls = []
    def native(cmd):
        calls.append(cmd)
        return {"status": "unknown", "evidence": "synthetic-unresolved"}
    assert ledger.execute(command(local, peer_id="other-peer"), native)["status"] == "unknown"
    original = fact("native-echo", direction="out", role="human")
    assert ledger.stage_out(copy.deepcopy(original), 10) == "ready"
    assert ledger.deferred_ready() == [original]
    def controls():
        with ledger._db() as db:
            value = {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table}")] for table in (
                "rx_command", "rx_tombstone", "rx_native", "rx_control", "rx_manual_fence", "rx_replica_owner")}
            value["deferred"] = [tuple(r) for r in db.execute("SELECT scope,event_id,peer_id,instance,deadline,state FROM rx_deferred")]
            return value
    before = controls()
    local.now[0] += 11
    retire(ledger, local.now[0])
    assert ledger.deferred_ready() == []
    refs(ledger, "native-echo", now=local.now[0], ready=local.now[0], deadline=START+200)
    error = None
    try:
        ledger.stage_out(copy.deepcopy(original), 10)
    except ProtocolError as exc:
        error = str(exc)
    ready = ledger.deferred_ready()
    assert controls() == before and len(calls) == 1
    assert error is None and ready == [original], {"error": error, "ready": ready}
