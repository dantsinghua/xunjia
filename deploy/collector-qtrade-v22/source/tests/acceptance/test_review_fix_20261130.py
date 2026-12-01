"""2026-11-30 review fixes for the collector host, institution lifecycle and app sources.

Real host SQLite state and lifecycle; protocol and native edges are injected.
"""
import asyncio
import hashlib
import os
import sqlite3
from types import SimpleNamespace

import pytest

from qtrade_agent.app import AgentApp
from qtrade_agent.bus.native_guard import XUNJIA_ACTOR, command_native_guard
from qtrade_agent.ossbox import institution as institution_module
from qtrade_agent.ossbox import xunjia_v22 as host_module
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from test_xunjia_v22_host import build, observe


def media_host(tmp_path, loop, provider):
    host, bridge, port = build(tmp_path, loop)
    manifests = []
    bridge.adapters["oss"].publish_manifest = lambda payload, message_id: manifests.append(payload)
    host.media_provider = provider
    normalize = port.normalize_native_message
    def with_media(row, live=False):
        data = normalize(row, live=live)
        if row["ext_msg_id"].startswith("media-"):
            data["media"] = [{"kind": "file", "media_id": 7}]
        return data
    port.normalize_native_message = with_media
    return host, bridge, manifests


def observe_native(host, native_id, event_id):
    host.observe(event="message", channel="qidian", account_id="qd90", event_id=event_id,
        payload={"account_id": "qd90", "session": {"id": "qd90:synthetic-peer", "kind": "private"},
                 "ext_msg_id": native_id, "dir": "in", "text": "quote " + native_id,
                 "ts_ms": 1_792_202_400_000, "revoked": False})


# Item 1: one broken media fact never blocks later events or the downlink tick.

def test_failed_media_event_is_published_and_later_events_and_bridge_continue(tmp_path):
    async def run():
        def provider(event):
            raise ValueError("NATIVE_MEDIA_SOURCE_LOST")
        host, bridge, manifests = media_host(tmp_path, asyncio.get_running_loop(), provider)
        observe_native(host, "media-1", "event-1")
        observe_native(host, "text-2", "event-2")
        result = await host.run_once()
        assert [row["ext_msg_id"] for row in bridge.published] == ["media-1", "text-2"]
        assert bridge.published[0]["media_state"] == "pending" and bridge.published[0]["attachments"] == []
        assert bridge.runs == 1 and result["errors"] == []
        assert host.media_failures >= 1 and host.status()["last_media_error"] == "NATIVE_MEDIA_SOURCE_LOST"
        for _ in range(host_module.MEDIA_ATTEMPTS):
            await host.run_once()
        assert manifests and manifests[-1]["media_state"] == "failed"
        with host._db() as db:
            assert db.execute("SELECT COUNT(*) FROM host_media").fetchone()[0] == 0
    asyncio.run(run())


def test_windows_spool_skips_directory_fsync(tmp_path, monkeypatch):
    raw = b"synthetic large attachment"
    sha = hashlib.sha256(raw).hexdigest()
    proxy = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith("__")})
    proxy.name = "nt"
    def no_directory_open(path, flags, *args):
        raise PermissionError("directories cannot be opened on Windows")
    proxy.open = no_directory_open
    monkeypatch.setattr(host_module, "os", proxy)
    async def run():
        provider = lambda event: {"attachments": [{"name": "a.bin", "sha256": sha, "size": len(raw)}],
                                  "media": event["media"], "media_state": "chunked", "_media_blobs": {sha: raw}}
        host, bridge, manifests = media_host(tmp_path, asyncio.get_running_loop(), provider)
        observe_native(host, "media-1", "event-1")
        await host.run_once()
        assert bridge.published[0]["media_state"] == "chunked" and host.media_failures == 0
        assert (tmp_path / "native-media" / sha).read_bytes() == raw
    asyncio.run(run())


def test_file_sources_are_spooled_by_stream_and_not_rehashed_while_unchanged(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 3_000_000)
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    hashed = []
    original = host_module._file_sha256
    monkeypatch.setattr(host_module, "_file_sha256", lambda path: hashed.append(path) or original(path))
    async def run():
        provider = lambda event: {"attachments": [{"name": "a.bin", "sha256": sha, "size": 3_000_000}],
                                  "media": event["media"], "media_state": "chunked", "_media_files": {sha: str(source)}}
        host, bridge, _ = media_host(tmp_path, asyncio.get_running_loop(), provider)
        observe_native(host, "media-1", "event-1")
        await host.run_once()
        await host.run_once()
        assert host.media_failures == 0 and hashed == []
        assert (tmp_path / "native-media" / sha).stat().st_size == 3_000_000
    asyncio.run(run())


# Item 3: I/O failures recover after replay; unverifiable identity stays closed.

def test_transient_intake_io_failure_recovers_after_backoff(tmp_path):
    async def run():
        host, bridge, _ = build(tmp_path, asyncio.get_running_loop())
        host._active = True
        begin = host.ledger.begin_inbound
        def fail_once(event_id, peer_id):
            host.ledger.begin_inbound = begin
            raise sqlite3.OperationalError("database is locked")
        host.ledger.begin_inbound = fail_once
        with pytest.raises(sqlite3.OperationalError):
            observe(host)
        assert not host.permission({"business_version": "2.2"}) and host.status()["state"] == "recovering"
        await host.run_once()
        assert host.status()["state"] == "recovering"
        host._intake_recovery["retry_at"] = 0
        await host.run_once()
        assert host._intake_ok and host.status()["state"] == "ready"
        assert host.permission({"business_version": "2.2"})
    asyncio.run(run())


def test_non_io_intake_failure_and_unverified_identity_stay_blocked(tmp_path):
    async def run():
        host, bridge, port = build(tmp_path, asyncio.get_running_loop())
        port.normalize_native_message = lambda row, live=False: (_ for _ in ()).throw(KeyError("ext_msg_id"))
        with pytest.raises(KeyError):
            observe(host)
        await host.run_once()
        assert host.status()["state"] == "blocked" and host.status()["intake_block"] == "NATIVE_INTAKE_FAILED"
        second, _, _ = build(tmp_path / "second", asyncio.get_running_loop())
        with second._db() as db:
            db.execute("INSERT INTO host_event(event_id,body) VALUES(?,?)",
                       ("old", '{"native_account_uid":"another","identity_epoch":0,"channel":"qidian"}'))
        await second.run_once()
        second._intake_recovery = None
        await second.run_once()
        assert second.status()["intake_block"] == "NATIVE_IDENTITY_UNVERIFIED" and not second._intake_ok
    asyncio.run(run())


# Item 2: background results reach status, channel_status and the directory heartbeat.

def test_run_results_are_exposed_in_status(tmp_path):
    async def run():
        host, bridge, _ = build(tmp_path, asyncio.get_running_loop())
        bridge.run_once = lambda: {"processed": 0, "errors": ["FILE_GATEWAY_DOWNLINK_UNAVAILABLE"]}
        await host.run_once()
        status = host.status()
        assert status["state"] == "degraded" and status["errors"] == ["FILE_GATEWAY_DOWNLINK_UNAVAILABLE"]
        assert status["checked_at"] is not None
        def broken():
            raise RuntimeError("COLLECTOR_LEDGER_UNAVAILABLE")
        bridge.run_once = broken
        with pytest.raises(RuntimeError):
            await host.run_once()
        assert host.status()["exception"] == "COLLECTOR_LEDGER_UNAVAILABLE"
    asyncio.run(run())


class Accounts:
    def __init__(self, state="running"):
        self.state = state
    def list_accounts(self, channel=None):
        return [{"id": "qd90", "channel": "qidian", "state": self.state, "self_uid": "10001"}] if channel == "qidian" else []


class FakeHost:
    def __init__(self):
        self._active, self._intake_ok, self._worker, self.starts, self.stops = False, True, None, 0, 0
    async def start(self):
        self._active = True; self.starts += 1
        self._worker = asyncio.get_running_loop().create_future(); self._worker.set_result(None)
    async def stop(self):
        self._active = False; self.stops += 1
        raise RuntimeError("SYNTHETIC_STOP_FAILURE")
    def status(self):
        return {"state": "degraded", "checked_at": 5.0, "errors": ["RECEIPT_PUBLICATION_PENDING"],
                "exception": None, "last_media_error": "NATIVE_MEDIA_SOURCE_LOST"}
    def get_session_reset_status(self, account_id):
        return {"available": True}


def institution(tmp_path, loop, uploads, host):
    from relay.file_gateway import GatewayAuth
    from relay.gateway_paths import CONTRACT, InstitutionKeys
    class Client:
        def __init__(self, path): self.queue_identity = ("synthetic-relay", path)
        def upload(self, name, blob): uploads.append(name)
        def pending(self): return 0
    settings = SimpleNamespace(workbench_id="synthetic-workbench", view=lambda: {"workbench_name": "desk"}, saved=lambda: None)
    return InstitutionCollectorHost(store=Accounts(), bus=SimpleNamespace(supports_xunjia_v22_guard=True),
        loop=loop, keys=InstitutionKeys.from_auth(GatewayAuth("synthetic", b"0123456789abcdef")),
        config={"workbench_name": "desk", "contract": CONTRACT}, settings=settings, data_dir=tmp_path,
        legacy_inbox_disabled=lambda: True, friends_provider=lambda _: [],
        organization_provider=lambda _: {"org_state": "empty", "org": {"departments": [], "members": []}},
        client_factory=Client, host_factory=lambda row: host)


def test_directory_heartbeat_and_channel_status_carry_collector_status(tmp_path):
    async def run():
        host = FakeHost()
        item = institution(tmp_path, asyncio.get_running_loop(), [], host)
        item.active = True
        await item.reconcile_accounts()
        row = item.directory_rows()[0]
        assert row["collector_status"] == {"state": "degraded", "checked_at": 5.0,
            "errors": ["RECEIPT_PUBLICATION_PENDING", "NATIVE_MEDIA_FAILED:NATIVE_MEDIA_SOURCE_LOST"]}
        assert item.get_session_reset_status("qd90")["channel_status"]["collector"]["state"] == "degraded"
        assert item.status()["accounts"]["10001"]["errors"] == ["RECEIPT_PUBLICATION_PENDING"]
    asyncio.run(run())


def test_reconcile_restarts_a_worker_that_ended(tmp_path):
    async def run():
        host = FakeHost()
        item = institution(tmp_path, asyncio.get_running_loop(), [], host)
        item.active = True
        await item.reconcile_accounts()
        await item.reconcile_accounts()
        assert host.starts == 2 and item.hosts[("qd90", "10001")] is host
    asyncio.run(run())


# Item 7: a stop timeout still stops hosts, publishes offline state, and frees the lease later.

def test_stop_timeout_completes_shutdown_and_releases_lease_after_loops_end(tmp_path, monkeypatch):
    from server.receiver_ledger import account_lock
    monkeypatch.setattr(institution_module, "STOP_TIMEOUT_SECONDS", 0.05)
    async def run():
        uploads, host = [], FakeHost()
        item = institution(tmp_path, asyncio.get_running_loop(), uploads, host)
        await item.start()
        release = asyncio.Event()
        stuck = asyncio.create_task(release.wait())
        item._tasks.append(stuck)
        before = len(uploads)
        await item.stop()
        assert host.stops == 1 and not item.hosts and len(uploads) > before
        assert item.errors["shutdown"] in ("COLLECTOR_STOP_TIMEOUT", "SYNTHETIC_STOP_FAILURE")
        assert item.settings.state == "stopped"
        directory = item.keys.binding(item.workbench, "directory")
        with pytest.raises(Exception):
            with account_lock(item.root / "collector-worker", directory, blocking=False):
                pass
        release.set()
        await asyncio.sleep(0.05)
        with account_lock(item.root / "collector-worker", directory, blocking=False):
            pass
    asyncio.run(run())


def test_native_host_stop_timeout_returns_without_dropping_the_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module, "STOP_TIMEOUT_SECONDS", 0.05)
    async def run():
        host, _, _ = build(tmp_path, asyncio.get_running_loop())
        release = asyncio.Event()
        host._worker = asyncio.create_task(release.wait())
        await host.stop()
        assert host._worker is not None and not host._active
        release.set()
        await host._worker
    asyncio.run(run())


# Item 17: a xunjia command without its guard is refused at the native boundary.

def test_xunjia_command_without_guard_is_denied_other_commands_unchanged():
    xunjia = SimpleNamespace(origin=SimpleNamespace(actor=XUNJIA_ACTOR))
    assert command_native_guard(xunjia)() is False
    guarded = SimpleNamespace(origin=xunjia.origin, _xunjia_native_guard=lambda: True)
    assert command_native_guard(guarded)() is True
    assert command_native_guard(SimpleNamespace(origin=SimpleNamespace(actor="operator"))) is None


def test_windows_credential_acl_rejects_broad_read_groups():
    from qtrade_agent.adapters.qidian.org import windows_broadly_readable
    def sids(*values):
        return lambda path: set(values)
    assert not windows_broadly_readable("key.bin", read_sids=sids("S-1-5-18", "S-1-5-21-1-2-3-1001"))
    for broad in ("S-1-1-0", "S-1-5-11", "S-1-5-32-545"):
        assert windows_broadly_readable("key.bin", read_sids=sids("S-1-5-18", broad))
    assert windows_broadly_readable("key.bin", read_sids=lambda path: None)
    def unreadable(path):
        raise OSError(5, "access denied")
    assert windows_broadly_readable("key.bin", read_sids=unreadable)


# Items 1, 11, 15, 18, 22: app-side sources.

class MediaStore:
    def __init__(self, tmp_path, rows, files):
        self.rows, self.files, self.root = rows, files, tmp_path
    def get(self, mid):
        return self.rows.get(mid)
    def read_file(self, mid):
        path = self.files.get(mid)
        return path.read_bytes() if path and path.exists() else None
    def abs_path(self, rel):
        return str(self.root / rel)


def app_with_media(tmp_path, rows, files, message=None):
    app = object.__new__(AgentApp)
    app.media = MediaStore(tmp_path, rows, files)
    app.store = SimpleNamespace(get_message=lambda mid: message)
    return app


def test_media_provider_handles_null_json_removed_files_and_streams_large_files(tmp_path):
    small = tmp_path / "small.bin"; small.write_bytes(b"small")
    large = tmp_path / "large.bin"; large.write_bytes(b"L" * 3_000_000)
    rows = {1: {"status": "ready", "size": 5, "mime": "image/png", "rel_path": "small.bin"},
            2: {"status": "ready", "size": 3_000_000, "mime": "", "rel_path": "large.bin"},
            3: {"status": "ready", "size": 9, "rel_path": "gone.bin"}}
    app = app_with_media(tmp_path, rows, {1: small, 3: tmp_path / "gone.bin"},
                         message={"media_json": None})
    facts = app._xunjia_institution_media({"native_message_id": "m", "media": [{"media_id": 1}, {"media_id": 2}]})
    assert facts["media_state"] == "chunked" and "content_base64" in facts["attachments"][0]
    assert facts["_media_files"] == {hashlib.sha256(large.read_bytes()).hexdigest(): str(large)}
    gone = app._xunjia_institution_media({"native_message_id": "m", "media": [{"media_id": 3}]})
    assert gone["media_state"] == "failed" and gone["media"][0]["state"] == "unavailable"
    pending = app_with_media(tmp_path, {4: {"status": "pending", "size": 5}}, {})
    assert pending._xunjia_institution_media({"media": [{"media_id": 4}]})["media_state"] == "pending"


def test_wechat_directory_uses_shared_peer_encoding_and_degraded_reads_contacts(tmp_path):
    from relay.protocol import wechat_peer
    from qtrade_agent.ossbox import xunjia_sources
    app = object.__new__(AgentApp)
    async def sessions():
        return [{"userName": "room@chatroom", "nickName": "Room"}]
    async def run():
        app.xunjia_v22_host = SimpleNamespace(loop=asyncio.get_running_loop())
        async def directory(row):
            return await sessions()
        app._xunjia_wechat_directory = directory
        return await asyncio.to_thread(app._xunjia_institution_friends, {"channel": "wechat"})
    contacts = asyncio.run(run())
    assert contacts[0]["peer_id"] == wechat_peer("room@chatroom")
    assert xunjia_sources.adb_serial({"seq": 3}) == "127.0.0.1:16003"
    seen = []
    app._maindb_for_uid = lambda uid, account: seen.append(account.state) or SimpleNamespace(exists=lambda: False)
    for state in ("running", "degraded"):
        with pytest.raises(RuntimeError, match="source_unavailable"):
            app._xunjia_v22_contacts({"id": "qd90", "channel": "qidian", "state": state, "self_uid": "1", "seq": 1})
    with pytest.raises(RuntimeError, match="not_running"):
        app._xunjia_v22_contacts({"id": "qd90", "channel": "qidian", "state": "error", "self_uid": "1", "seq": 1})
    assert seen == ["running", "degraded"]


def test_legacy_inbox_probe_reflects_the_actual_assembly():
    app = object.__new__(AgentApp)
    assert app._legacy_xunjia_inbox_absent() is True
    app.xunjia_inbox = object()
    assert app._legacy_xunjia_inbox_absent() is False


# Item 21: saving always applies the same mTLS contract the runtime client uses.

def test_settings_precheck_requires_client_certificate_for_any_host():
    from qtrade_agent.ossbox.collector_settings import CollectorReportingSettings
    values = {}
    store = SimpleNamespace(settings_get=values.get, settings_set=lambda key, value, actor: values.__setitem__(key, value))
    settings = CollectorReportingSettings(store, vault=None)
    body = {"workbench_name": "desk", "base_url": "https://relay.example.invalid", "key": "k", "sm4_key": "0123456789abcdef"}
    with pytest.raises(Exception) as error:
        asyncio.run(settings._prepare(body))
    assert getattr(error.value, "reason", "") == "file_tls_client_cert_required"
