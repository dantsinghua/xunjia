"""Durable collector controls across polling pages and restart (no native IM)."""
from tests.tls_material import ready_collector
import hashlib
from types import SimpleNamespace

from relay.collector_bridge import CollectorBridge
from relay.protocol import Binding
from server.file_gateway_transport import FileGatewayTransport
from server.receiver_ledger import ReceiverLedger


class LocalQueue:
    def __init__(self, name):
        self.queue_identity = name

    def download(self):
        return None

    def upload(self, name, blob):
        return {"file_key": name}


def collector(root, actions, *, on_claim=None):
    binding = Binding("test-owner", "test-account", "test-workbench", b"a" * 32, b"b" * 32)
    ledger = ReceiverLedger(root / "receiver.sqlite", binding, clock=lambda: 500)
    adapter = ready_collector(FileGatewayTransport(binding, LocalQueue("down"), LocalQueue("up"),
                                   root / "publication.sqlite", role="collector", clock=lambda: 500))

    def native(command):
        if on_claim:
            on_claim(adapter, command)
        if not ledger.permission(command):
            return {"status": "cancelled", "evidence": "permission-withdrawn"}
        actions.append(command["command_id"])
        return {"status": "sent", "evidence": "local-count"}

    bridge = ready_collector(CollectorBridge(ledger=ledger, adapters={"oss": adapter}, native_send=native,
                             native_reconcile=lambda cmd: {"status": "unknown", "evidence": "no-receipt"}))
    return SimpleNamespace(ledger=ledger, adapter=adapter, bridge=bridge)


def cmd(identity, *, version=1, peer="test-peer"):
    return dict(account_epoch=0, source_watermark=0, business_version='2.2', kind='send_text', op='send_text', owner_user_id="test-owner", account_uid="test-account", workbench_id="test-workbench",
                command_id=identity, peer_id=peer, text="test", transport="oss", control_version=version,
                content_hash=hashlib.sha256(b"test").hexdigest(), expires_at=1000)


def stage(adapter, pos, kind, command):
    env = adapter._command(command, kind)
    verified = adapter.codec.unpack(adapter.codec.pack(env))
    return adapter.store.stage(adapter.stream, "v1", pos, verified)


def test_cancel_beyond_first_page_survives_restart(tmp_path):
    actions = []
    old = collector(tmp_path, actions)
    original, other = cmd("one"), cmd("other", peer="other-peer")
    stage(old.adapter, 1, "command", original)
    stage(old.adapter, 2, "command", other)
    stage(old.adapter, 3, "cancel", original)
    live = collector(tmp_path, actions)
    for _ in range(3):
        assert live.bridge.run_once(limit=1)["errors"] == []
    assert actions == ["other"]
    assert not live.adapter.store.pending(live.adapter.stream)


def test_preselected_command_waits_for_control_handoff(tmp_path):
    actions = []
    h = collector(tmp_path, actions)
    original = cmd("one")
    stage(h.adapter, 1, "command", original)
    assert h.adapter._poll_pending(1, True)[0]["kind"] == "command"
    cancel = stage(h.adapter, 2, "cancel", original)
    assert h.ledger.execute(original, lambda command: actions.append(command))["evidence"] == "local-control-awaiting-application"
    assert not actions
    # Crash between receiver commit and transport acknowledgement must be harmless.
    assert h.ledger.cancel(original)["status"] == "cancelled"
    restarted = collector(tmp_path, actions)
    assert restarted.bridge.run_once(limit=1)["processed"] == 1
    restarted.adapter.store.ack(cancel)
    assert restarted.bridge.run_once(limit=1)["processed"] == 1
    assert not actions


def test_cancel_after_claim_is_visible_at_final_native_permission(tmp_path):
    actions = []
    h = collector(tmp_path, actions, on_claim=lambda a, c: stage(a, 2, "cancel", c))
    stage(h.adapter, 1, "command", cmd("one"))
    assert h.bridge.run_once(limit=1)["errors"] == []
    assert not actions
    assert h.bridge.run_once(limit=1)["errors"] == []
    assert not actions


def test_cancellation_does_not_block_another_peer_or_newer_version(tmp_path):
    actions = []
    h = collector(tmp_path, actions)
    stage(h.adapter, 1, "cancel", cmd("one"))
    for c in (cmd("new", version=2), cmd("other", peer="different-peer")):
        with h.adapter.store.execution_gate(c) as allowed:
            assert allowed
    with h.adapter.store.execution_gate(cmd("same-version")) as allowed:
        assert not allowed


def test_control_admission_cannot_interleave_with_a_local_grant(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread, main_thread

    h = collector(tmp_path, [])
    command = cmd("one")
    store = h.adapter.store
    competing = Event()
    lock = store.control_lock

    def observed_lock():
        if current_thread() is not main_thread():
            competing.set()
        return lock()

    monkeypatch.setattr(store, "control_lock", observed_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store.execution_gate(command) as allowed:
            assert allowed
            task = pool.submit(stage, h.adapter, 1, "cancel", command)
            assert competing.wait(5)
            assert not task.done()
        task.result(timeout=5)
        with store.execution_gate(command) as allowed:
            assert not allowed


def test_restart_applies_a_previously_admitted_cancel_after_envelope_timeout(tmp_path):
    actions = []
    h = collector(tmp_path, actions)
    command = cmd("one")
    stage(h.adapter, 1, "command", command)
    cancel = h.adapter._command(command, "cancel")
    cancel["expires_at"] = 501
    admitted = h.adapter.codec.unpack(h.adapter.codec.pack(cancel))
    h.adapter.store.stage(h.adapter.stream, "v1", 2, admitted)
    recovered = collector(tmp_path, actions)
    recovered.bridge.codec.clock = recovered.adapter.codec.clock = lambda: 510
    assert recovered.bridge.run_once(limit=2)["errors"] == []
    assert not actions
