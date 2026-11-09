"""One real retry_data regression: expired media head must not starve live tail."""
import base64
import hashlib
import os

import pytest

from relay.file_gateway import FileGatewayError
from relay.gateway_paths import CONTRACT
from server.transports import register_retained_media_refs
from test_collector_replica_retention_20261102 import local, event, START


def test_retry_limit_one_progresses_past_expired_media_without_forging_ack_or_head_time(local):
    port, store, binding = local.port, local.port.store, local.binding
    owner = dict(owner="qtrade-local", scope=store.scope, owner_user_id=binding.owner_user_id,
                 workbench_id=binding.workbench_id, account_uid=binding.account_uid, channel=binding.channel)
    store.scrub_replica_bodies(owner_scope=owner,
        source_deadlines={"event:retry-head": START+600, "event:retry-tail": START+600},
        now=START, limit=100)
    for index, (name, deadline) in enumerate((("retry-head", START+10), ("retry-tail", START+200))):
        local.now[0] = START + index  # Strict last_at order, no SQL timestamp manipulation.
        port.queue_event(event(event_id=name, ext_msg_id=name, occurred_at=local.now[0]))
        raw = ("synthetic-" + name).encode()
        sha = hashlib.sha256(raw).hexdigest()
        registered = register_retained_media_refs(path=store.path, owner_scope=owner,
            file_identity=dict(fsid=os.statvfs(store.path).f_fsid, inode=store.path.stat().st_ino),
            references=[dict(source="event:"+name, target_kind="manifest", target_id=name,
                media_id=index+1, first_seen_ms=START*1000, ready_ms=local.now[0]*1000,
                sha256=sha, media_deadline_ms=deadline*1000)], now=local.now[0])
        assert len(registered) == 1 and registered[0]["live"] is True
        payload = dict(contract=CONTRACT, op="media_chunk", sha256=sha, size=len(raw),
                       position=0, chunks=1, data=base64.b64encode(raw).decode())
        kwargs = dict(message_id=name, retained_media_refs=tuple(r["reference_id"] for r in registered))
        if index == 0:
            # Gateway receives the immutable data, but the response is lost.
            # This establishes real UNKNOWN evidence which retries must retain.
            local.gateway.lose_upload = True
            with pytest.raises(FileGatewayError):
                port.publish_manifest(payload, **kwargs)
            local.gateway.lose_upload = False
        else:
            port.publish_manifest(payload, **kwargs)

    consumer = local.gateway.client("up")
    initial_count = consumer.pending()
    assert initial_count == 2
    initial = [port.codec.unpack(consumer.download().content)["message_id"] for _ in range(initial_count)]
    assert initial == ["retry-head", "retry-tail"] and consumer.pending() == 0
    local.now[0] = START + 40
    with store.db() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM ip_delivery ORDER BY last_at")]
        unknown = [tuple(row) for row in db.execute("SELECT * FROM fg_upload ORDER BY rowid")]
        packet_control = [tuple(row) for row in db.execute("SELECT scope,id,fingerprint,expires,replay FROM tx_packet ORDER BY rowid")]
        source_control = [tuple(row) for row in db.execute("SELECT id,seq,original_hash,uploaded,replay FROM tx_event ORDER BY seq")]
    assert [row["id"] for row in rows] == ["retry-head", "retry-tail"]
    assert all(row["acked"] == 0 and row["blob"] and row["last_at"] < local.now[0]-30 for row in rows)
    assert rows[0]["last_at"] < rows[1]["last_at"]
    assert [port.codec.unpack(bytes(row["blob"]))["payload"]["op"] for row in rows] == ["media_chunk", "media_chunk"]
    assert [store.blob_expired(row["blob"]) for row in rows] == [True, False]
    assert any(row[2] == "UNKNOWN" for row in unknown)

    seen, counts = [], []
    for _ in range(3):
        assert consumer.pending() == 0
        port.retry_data(limit=1)
        count = consumer.pending()
        assert count <= 1, "bounded retry must not upload an unbounded default batch"
        counts.append(count)
        seen.extend(port.codec.unpack(consumer.download().content)["message_id"] for _ in range(count))
    with store.db() as db:
        after = {row["id"]: dict(row) for row in db.execute("SELECT * FROM ip_delivery")}
        assert [tuple(row) for row in db.execute("SELECT * FROM fg_upload ORDER BY rowid")] == unknown
        assert [tuple(row) for row in db.execute("SELECT scope,id,fingerprint,expires,replay FROM tx_packet ORDER BY rowid")] == packet_control
        assert [tuple(row) for row in db.execute("SELECT id,seq,original_hash,uploaded,replay FROM tx_event ORDER BY seq")] == source_control
    # Expired body disposal is allowed; forging head ACK/time/attempts is not.
    assert {k: v for k, v in after["retry-head"].items() if k != "blob"} == {
        k: v for k, v in rows[0].items() if k != "blob"}
    for key in ("scope", "id", "kind", "fingerprint", "first_at", "acked"):
        assert after["retry-tail"][key] == rows[1][key]
    print("MEDIA_RETRY_PROGRESS", {"initial": initial, "media_expired": [True, False],
        "counts": counts, "retried": seen, "head_last_at": after["retry-head"]["last_at"],
        "head_attempts": after["retry-head"]["attempts"], "unknown_preserved": True})
    assert seen == ["retry-tail"], "expired media head permanently blocked a valid unACKed successor"
