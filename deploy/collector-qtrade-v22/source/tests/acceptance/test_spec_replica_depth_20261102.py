"""B6 remaining host replicas: real Store/host/bridge/transport, tmp state only.

No capture producer or retired-owner gates are imported or changed here.
Only the file gateway boundary and unused native bus are synthetic.
"""
import asyncio
import json
import hashlib
import gc
import sqlite3
import weakref
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from qtrade_agent.events import message_payload
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from qtrade_agent.models import Message, Session
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from qtrade_agent.store import Store
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys

DAY = 86400
START = 1800000000
BODY = "SYNTHETIC-B6-PRIVATE-HOST-BODY"


class Queue:
    def __init__(self, path):
        self.queue_identity = ("synthetic-b6", path)
        self.sent = []

    def pending(self):
        return 0

    def upload(self, name, blob):
        self.sent.append((name, blob))
        return {"file_key": name, "file_name": name}


@pytest.fixture
def local(tmp_path, monkeypatch, registered_host):
    now = [START]
    monkeypatch.setattr("qtrade_agent.ossbox.xunjia_v22.time.time", lambda: now[0])
    store = Store(str(tmp_path / "agent.db"), clock=lambda: int(now[0] * 1000)).open()
    store.ensure_account("qd90", "qidian", state="running", self_uid="10001")
    loop = asyncio.new_event_loop()
    queues = {}
    def client(path):
        return queues.setdefault(path, Queue(path))
    owner = InstitutionCollectorHost(
        store=store, bus=SimpleNamespace(supports_xunjia_v22_guard=True), loop=loop,
        keys=InstitutionKeys.from_auth(GatewayAuth("synthetic-b6", b"0123456789abcdef")),
        config={"workbench_name": "synthetic-b6"},
        settings=SimpleNamespace(workbench_id="synthetic-wb"), data_dir=tmp_path,
        legacy_inbox_disabled=lambda: True, friends_provider=lambda *_: [],
        organization_provider=lambda: {}, clock=lambda: now[0], client_factory=client)
    host = registered_host(owner, store.get_account('qd90'))
    state = SimpleNamespace(now=now, store=store, owner=owner, host=host, root=tmp_path,
                            transport=host.bridge.adapters["oss"])
    del host, owner
    yield state
    loop.close()
    store.close()


def observe(local, *, ext="native-one", media=None):
    msg = Message(account_id="qd90", channel="qidian",
        session=Session("qd90", "20002", "private"), dir="in", type="text",
        text=BODY, ts_ms=int(local.now[0] * 1000), source="qidian_db",
        ext_msg_id=ext, media=media or [])
    result = local.store.ingest(msg, now_ms=int(local.now[0] * 1000))
    msg.id = result.id
    payload = message_payload(msg, late_after_s=60)
    local.host.observe(event="message", payload=payload, account_id=msg.account_id,
                       event_id="ws-" + ext, channel="qidian", source_seq=1)
    with local.host._db() as db:
        row = db.execute("SELECT body FROM host_event").fetchone()
    assert row is not None, "fixture must reach the real host journal"
    return json.loads(row[0])


def test_host_expired_pending_event_cannot_publish_after_source_message_cleanup(local):
    observe(local)
    local.now[0] += 31 * DAY
    MaintenanceService(local.store, cfg=RetentionConfig(), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
    assert local.store.count_messages("qd90") == 0
    local.host._flush_native()
    assert local.transport.outbound.sent == [], "expired host replica was published with a fresh envelope"


def test_host_published_body_does_not_live_forever(local):
    observe(local)
    local.host._flush_native()
    assert len(local.transport.outbound.sent) == 1
    local.now[0] += 31 * DAY
    local.host._flush_native()
    with local.host._db() as db:
        body = db.execute("SELECT body FROM host_event").fetchone()[0]
    assert BODY not in body, "published=1 is delivery evidence, not indefinite body retention"


def test_host_live_replica_retains_original_sequence_and_dedup(local):
    observe(local)
    local.now[0] += DAY
    local.host._flush_native()
    local.host._flush_native()
    assert len(local.transport.outbound.sent) == 1
    with local.transport.store.db() as db:
        assert db.execute("SELECT MAX(seq) FROM tx_event").fetchone()[0] == 1
    with local.host._db() as db:
        assert BODY in db.execute("SELECT body FROM host_event").fetchone()[0]


@pytest.mark.parametrize("level,days", [("account", 14), ("session", 7)])
def test_host_respects_stricter_account_or_session_deadline(local, level, days):
    observe(local)
    if level == "account":
        local.store.patch_account("qd90", retention_days=days)
    else:
        local.store.patch_account("qd90", retention_days=14)
        local.store.con.execute("UPDATE sessions SET retention_days=? WHERE id=?", (days, "qd90:20002"))
    local.now[0] += (days + 1) * DAY
    local.host._flush_native()
    assert local.transport.outbound.sent == [], f"host ignored {level} source deadline"


def pending_media(event):
    return {"media_state": "pending", "media": event["media"], "attachments": []}


def test_host_media_checked_at_does_not_extend_original_body_deadline(local):
    local.host.media_provider = pending_media
    observe(local, media=[{"media_id": 7, "state": "pending", "kind": "image"}])
    local.host._flush_native()
    with local.host._db() as db:
        assert db.execute("SELECT COUNT(*) FROM host_media").fetchone()[0] == 1
    local.now[0] += 31 * DAY
    # Existing polling legitimately updates this; it is not a source timestamp.
    with local.host._db() as db:
        db.execute("UPDATE host_media SET checked_at=?", (local.now[0],))
    local.host._flush_media()
    with local.host._db() as db:
        bodies = [row[0] for row in db.execute("SELECT body FROM host_media")]
    assert BODY not in json.dumps(bodies), "recent checked_at kept expired media event text alive"


def test_expired_media_cannot_publish_new_bytes_when_provider_recovers(local):
    local.host.media_provider = pending_media
    observe(local, media=[{"media_id": 7, "state": "pending", "kind": "image"}])
    local.host._flush_native()
    local.transport.outbound.sent.clear()
    local.now[0] += 31 * DAY
    raw = b"synthetic-b6-late-media"
    sha = hashlib.sha256(raw).hexdigest()
    local.host.media_provider = lambda event: {
        "media_state": "chunked", "media": event["media"],
        "attachments": [{"sha256": sha, "size": len(raw), "mime": "image/png"}],
        "_media_blobs": {sha: raw}}
    local.host._flush_media()
    assert local.transport.outbound.sent == [], "expired event emitted newly available media chunks"


def test_message_expiry_preserves_same_hash_media_with_live_neighbor_reference(local):
    raw = b"synthetic-shared-hash-neighbor"
    sha = hashlib.sha256(raw).hexdigest()
    path = local.root / "media" / sha
    path.parent.mkdir()
    path.write_bytes(raw)
    now_ms = START * 1000
    local.store.con.execute("INSERT INTO media(id,sha256,kind,mime,size,rel_path,status,ref_count,first_seen_ms,ready_ms) "
        "VALUES(7,?,'image','image/png',?,?,'ready',2,?,?)",
        (sha, len(raw), "media/" + sha, now_ms, now_ms))
    local.now[0] = START - 31 * DAY
    observe(local, media=[{"media_id": 7, "state": "ready"}])
    local.store.ensure_account("qd91", "qidian", state="running", self_uid="10002")
    local.now[0] = START
    msg = Message(account_id="qd91", channel="qidian", session=Session("qd91", "20003", "private"),
        dir="in", type="image", text="synthetic-live-neighbor", ts_ms=now_ms,
        source="qidian_db", ext_msg_id="neighbor-native", media=[{"media_id": 7, "state": "ready"}])
    neighbor = local.store.ingest(msg, now_ms=now_ms)
    MaintenanceService(local.store, cfg=RetentionConfig(), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: now_ms).cleanup_once()
    assert local.store.get_message(neighbor.id) is not None
    assert path.read_bytes() == raw
    row = local.store.con.execute("SELECT status,ref_count FROM media WHERE id=7").fetchone()
    assert tuple(row) == ("ready", 1)


def test_second_host_thread_cannot_publish_media_snapshot_after_expiry(local):
    local.host.media_provider = pending_media
    observe(local, media=[{"media_id": 7, "state": "pending", "kind": "image"}])
    local.host._flush_native()
    local.transport.outbound.sent.clear()
    stale = local.owner._make_host(local.store.get_account("qd90"))
    read, resume = Event(), Event()
    raw = b"synthetic-held-media-snapshot"
    sha = hashlib.sha256(raw).hexdigest()
    def provider(event):
        read.set()
        assert resume.wait(10), "test release was not signalled"
        return {"media_state": "chunked", "media": event["media"],
                "attachments": [{"sha256": sha, "size": len(raw), "mime": "image/png"}],
                "_media_blobs": {sha: raw}}
    stale.media_provider = provider
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(stale._flush_media)
        try:
            assert read.wait(10), "second real host did not reach media provider"
            local.now[0] += 31 * DAY
            local.host._flush_native()
            assert local.transport.outbound.sent == [], "maintenance itself republished old media"
        finally:
            resume.set()
        future.result(timeout=10)
    assert local.transport.outbound.sent == [], "held media snapshot bypassed current expiry"


def test_maintenance_reclaims_verified_retired_host_without_live_collector(local):
    """Existing daily maintenance must reach a root registered while ownership was valid.

    No scrub helper is called, no live host is passed to maintenance, no directory
    scan is supplied by the test. The factory is the trusted admission boundary.
    """
    observe(local)
    local.host._flush_native()
    host_path = local.host.state_path
    with local.host._db() as db:
        control = [tuple(row) for row in db.execute("SELECT * FROM host_native")]
    # Reproduce the existing coordinator removal path without starting workers.
    local.owner.hosts[("qd90", "10001")] = local.host
    local.store.set_account_state("qd90", "stopped")
    asyncio.run(local.owner.reconcile_accounts())
    assert local.owner.hosts == {}
    weak_host = weakref.ref(local.host)
    local.host = local.transport = local.owner = None
    gc.collect()
    assert weak_host() is None, "fixture must not retain a cleanup-capable host"
    local.store.close()
    local.now[0] += 31 * DAY
    # Real Store reopen prevents an in-memory-only callback from satisfying this gate.
    reopened = Store(str(local.root / "agent.db"), clock=lambda: int(local.now[0] * 1000)).open()
    try:
        MaintenanceService(reopened, cfg=RetentionConfig(), data_dir=str(local.root),
            disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
        assert reopened.count_messages("qd90") == 0
        with sqlite3.connect(host_path) as db:
            assert list(db.execute("SELECT * FROM host_native")) == control
            bodies = list(db.execute("SELECT body FROM host_event"))
        assert BODY not in json.dumps(bodies), "daily maintenance omitted retired verified host root"
    finally:
        reopened.close()
