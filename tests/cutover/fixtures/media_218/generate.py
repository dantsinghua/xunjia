"""Generate a synthetic legacy ledger using an explicitly supplied 2.2.18 wheel.

Run with Python -I to avoid source/site-module shadowing. The normal acceptance
test consumes ledger.sql + manifest.json and does not need the historical wheel.
"""
import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile

WHEEL_SHA = "214b550a72ecdbc5c564352e9ad6d1f09a369d52e6560793d4a33457d7598c8d"
START = 1800000000
RAW = (b"legacy-authenticated-inline-A", b"legacy-authenticated-inline-B")


def main():
    wheel = Path(sys.argv[1]).resolve()
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == WHEEL_SHA
    sys.path.insert(0, str(wheel))
    from relay.protocol import Binding, envelope
    from server.transports import _Store
    import relay.protocol
    import server.transports
    assert str(wheel) in relay.protocol.__file__ and str(wheel) in server.transports.__file__
    binding = Binding("synthetic-legacy-owner", "synthetic-legacy-account",
                      "synthetic-legacy-workbench", b"k" * 16, b"s" * 32)
    with tempfile.TemporaryDirectory(prefix="media218-generate-", dir=sys.argv[2] if len(sys.argv) > 2 else None) as temp:
        store = _Store(Path(temp) / "ledger.sqlite3", binding, clock=lambda: START)
        owner = dict(owner="qtrade-local", scope=store.scope, owner_user_id=binding.owner_user_id,
                     workbench_id=binding.workbench_id, account_uid=binding.account_uid, channel=binding.channel)
        store.scrub_replica_bodies(owner_scope=owner,
            source_deadlines={"event:legacy-inline": START + 600}, now=START, limit=100)
        data = {"event_id": "legacy-inline", "peer_id": "synthetic-peer", "text": "legacy retained text",
                "direction": "in", "occurred_at": START, "ext_msg_id": "legacy-native",
                "attachments": [{"name": f"legacy-{i}.png", "mime": "image/png", "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "content_base64": base64.b64encode(raw).decode()} for i, raw in enumerate(RAW)]}
        value = store.event(data)
        wire = envelope(binding, "event", value, message_id="legacy-inline", peer_id="synthetic-peer",
                        created_at=START, expires_at=START + 500)
        blob = store.packet("event-legacy-inline", wire, store.codec)
        authenticated = store.codec.unpack(blob)
        store.stage("legacy-stream", "v1", 1, authenticated)
        with store.db() as db:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            assert "replica_policy" in tables and "replica_provenance" in tables
            assert "replica_media_body" not in tables
            assert db.execute("SELECT COUNT(*) FROM replica_provenance").fetchone()[0] >= 3
            dump = ("\n".join(db.iterdump()) + "\n").encode()
    output = Path(__file__).resolve().parent
    (output / "ledger.sql").write_bytes(dump)
    manifest = dict(synthetic_only=True, wheel_version="2.2.18", wheel_sha256=WHEEL_SHA,
        generator_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        sql_sha256=hashlib.sha256(dump).hexdigest(), sql_bytes=len(dump), tables=tables,
        writer="real 2.2.18 _Store.event/packet/Codec.unpack/stage after explicit opt-in",
        binding=dict(owner_user_id=binding.owner_user_id, account_uid=binding.account_uid,
                     workbench_id=binding.workbench_id, channel=binding.channel,
                     seal_key_hex=(b"k" * 16).hex(), sign_key_hex=(b"s" * 32).hex()),
        start=START, source="legacy-inline", stream="legacy-stream",
        hashes=[hashlib.sha256(raw).hexdigest() for raw in RAW])
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"sql_sha256": manifest["sql_sha256"], "sql_bytes": len(dump), "tables": len(tables)}))


if __name__ == "__main__":
    main()
