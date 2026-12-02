"""Independent checks for stalled media at a page head or after an interrupted text publish."""
import asyncio
from contextlib import closing, nullcontext
from hashlib import sha256
import json
import sqlite3
from types import SimpleNamespace

import pytest
from relay.protocol import ProtocolError
from server.file_gateway_transport import CollectorNotReady
from test_xunjia_v22_host import build, observe
from test_spec_replica_depth_20261102 import local, observe as commit_message
from test_spec_host_shared_media_retention_20261103 import prepare_media


@pytest.fixture
def open_core(tmp_path):
    with closing(asyncio.new_event_loop()) as loop:
        stores = []
        def open_host():
            host, bridge, _ = build(tmp_path, loop)
            stores.append(host.store.con)
            return host, bridge
        yield open_host
        for connection in stores:
            connection.close()


def media_queue(host, count, prepare, published):
    # Only the external source, remote publication and expiry clock are replaced.
    # Page selection, per-row error handling and committed fingerprints use the host database.
    host.retention_owner = SimpleNamespace(lock=nullcontext, cleanup=lambda now: None)
    host._retention_guard = lambda event: nullcontext(True)
    host.media_provider = prepare
    host._prepare_media = prepare
    host._restore_inline_event = lambda event, facts: None
    host._publish_media_manifest = lambda adapter, event, payload, identity, attachments: published.add(event["event_id"])
    with host._db() as db:
        for index in range(count):
            identity = f"item-{index}"
            event = dict(event_id=identity, ext_msg_id=identity, peer_id="peer", media_manifest_id="media-" + identity)
            db.execute("INSERT INTO host_media(event_id,body) VALUES(?,?)", (identity, json.dumps(event)))


@pytest.mark.parametrize("count,blocked", [(2, {0}), (41, {0, 20})], ids=["same-page", "multiple-pages"])
def test_bad_page_heads_preserve_other_publications_and_recover(open_core, count, blocked):
    host, _ = open_core()
    failed = {f"item-{n}" for n in blocked}
    published = set()
    def prepare(event):
        if event["event_id"] in failed:
            raise OSError("transient media read")
        return dict(attachments=[], media=[], media_state="pending")
    media_queue(host, count, prepare, published)
    all_ids = {f"item-{n}" for n in range(count)}
    pages = (count + 19) // 20
    for _ in range(pages):
        host._flush_media()
    assert published == all_ids - failed
    with host._db() as db:
        states = dict(db.execute("SELECT event_id,fingerprint FROM host_media"))
    assert set(states) == all_ids
    assert {key for key, value in states.items() if not value} == failed
    failed.clear()
    for _ in range(pages):
        host._flush_media()
    assert published == all_ids


@pytest.mark.parametrize("error", [ProtocolError, CollectorNotReady, sqlite3.IntegrityError])
def test_permission_protocol_and_integrity_failures_still_abort_the_batch(open_core, error):
    host, _ = open_core()
    published = set()
    failure = error("hard failure")
    def prepare(event):
        raise failure
    media_queue(host, 2, prepare, published)
    with pytest.raises(error) as stopped:
        host._flush_media()
    assert stopped.value is failure
    assert not published
    with host._db() as db:
        assert db.execute("SELECT count(*) FROM host_media WHERE fingerprint=''").fetchone()[0] == 2


def unavailable(event):
    raise OSError("transient media read")


@pytest.mark.parametrize("incomplete_inline", [False, True], ids=["pending-text", "protected-inline"])
def test_restart_preserves_frozen_text_and_never_replaces_missing_attachment_bytes(open_core, incomplete_inline):
    host, bridge = open_core()
    normalize = host.port.normalize_native_message
    references = [{"type": "file", "name": "document"}]
    host.port.normalize_native_message = lambda row, **kw: {**normalize(row, **kw), "media": references}
    host.media_provider = unavailable
    bridge.fail_publication = True
    observe(host, event_id="committed-media", text="stored text")
    with pytest.raises(OSError):
        host._flush_native()
    with host._db() as db:
        row = db.execute("SELECT event_id,body,published FROM host_event").fetchone()
        frozen = json.loads(row["body"])
        assert row["published"] == 0 and frozen["media"] == references
        assert frozen["media_state"] == "pending" and frozen["attachments"] == []
        if incomplete_inline:
            frozen.update(media_state="ready", attachments=[{"sha256": sha256(b"old").hexdigest(), "size": 3}])
            db.execute("UPDATE host_event SET body=? WHERE event_id=?", (json.dumps(frozen), row["event_id"]))
    restarted, outbound = open_core()
    restarted.media_provider = unavailable
    restarted._active = True
    for _ in range(2):
        restarted._flush_native()
    with restarted._db() as db:
        row = db.execute("SELECT body,published FROM host_event").fetchone()
    assert json.loads(row["body"]) == frozen
    if incomplete_inline:
        assert not outbound.published and row["published"] == 0 and not restarted._publication_ready()
    else:
        assert outbound.published == [frozen] and row["published"] == 1 and restarted._publication_ready()


@pytest.mark.parametrize("format_", ["inline", "chunked"])
@pytest.mark.parametrize("condition", ["intact", "missing", "corrupt", "expired", "foreign-reference"])
def test_reopened_original_bytes_require_current_exact_retention_proof(local, registered_host, monkeypatch, format_, condition):
    import base64
    from relay.gateway_paths import CHUNK_BYTES

    prepare_media(local)
    raw = b"original-inline" if format_ == "inline" else b"x" * (CHUNK_BYTES + 7)
    digest = sha256(raw).hexdigest()
    media_id, = local.store.con.execute("SELECT id FROM media").fetchone()
    local.store.con.execute("UPDATE media SET sha256=? WHERE id=?", (digest, media_id))
    item = dict(sha256=digest, size=len(raw), mime="application/octet-stream")
    def source(event):
        facts = dict(attachments=[dict(item)], media=event["media"], media_state="ready" if format_ == "inline" else "chunked")
        if format_ == "inline":
            facts["attachments"][0]["content_base64"] = base64.b64encode(raw).decode("ascii")
        else:
            facts["_media_blobs"] = {digest: raw}
        return facts
    old = local.host
    old.media_provider = source
    commit_message(local, ext="source-reference", media=[{"media_id": media_id, "state": "ready", "kind": "file"}])
    def interrupted(*args, **kwargs):
        raise OSError("original publication interrupted")
    monkeypatch.setattr(old.bridge, "publish_native", interrupted)
    with pytest.raises(OSError):
        old._flush_native()
    with old._db() as db:
        row = db.execute("SELECT event_id,body,published FROM host_event").fetchone()
        assert row["published"] == 0
        original = json.loads(row["body"])
        assert original["attachments"][0]["sha256"] == digest
        event_key = "event:" + row["event_id"]
        refs = old.retention_owner.media_refs(db, source=event_key)
        assert refs and all(old.retention_owner.media_live(ref, int(local.now[0] * 1000)) for ref in refs)
        if condition in ("expired", "foreign-reference"):
            # Affect only one required target, leaving the other chunk's proof valid.
            changed = refs[-1]["reference_id"]
            if condition == "expired":
                local.now[0] = max(local.now[0], (refs[-1]["ready_ms"] + 100) / 1000)
                db.execute("UPDATE host_media_ref SET media_deadline_ms=ready_ms WHERE reference_id=?", (changed,))
            else:
                db.execute("UPDATE host_media_ref SET target_kind='manifest',target_id='different-target' WHERE reference_id=?", (changed,))
        elif condition in ("missing", "corrupt"):
            if format_ == "inline":
                if condition == "missing":
                    del original["attachments"][0]["content_base64"]
                else:
                    original["attachments"][0]["content_base64"] = base64.b64encode(b"?" * len(raw)).decode("ascii")
                db.execute("UPDATE host_event SET body=? WHERE event_id=?", (json.dumps(original), row["event_id"]))
            else:
                spool = old.state_path.parent / "native-media" / digest
                if condition == "missing":
                    spool.unlink()
                else:
                    spool.write_bytes(b"?" * len(raw))
    host = registered_host(local.owner, local.store.get_account(old.port.account_id))
    host.media_provider = unavailable
    publications = []
    monkeypatch.setattr(host.bridge, "publish_native", lambda body, **kw: publications.append(body))
    host._flush_native()
    with host._db() as db:
        record = db.execute("SELECT published FROM host_event WHERE event_id=?", (row["event_id"],)).fetchone()
    if condition == "intact":
        assert publications == [original] and record["published"] == 1
    else:
        assert not publications and record["published"] == 0
