"""Factory admission must validate the requested owner before opening its ledgers."""
import os
import json
import sqlite3

import pytest

from qtrade_agent.events import message_payload
from qtrade_agent.maintenance import MaintenanceService, RetentionConfig, FakeDisk
from qtrade_agent.models import Message, Session
from test_spec_replica_depth_20261102 import local, observe, BODY, DAY


def test_same_registered_host_can_be_reconstructed(local):
    rebuilt = local.owner._make_host(local.store.get_account("qd90"))
    assert rebuilt.state_path == local.host.state_path
    assert rebuilt.retention_owner.record["account_id"] == "qd90"


def test_stopped_local_slot_does_not_block_replacement_with_same_native_identity(local, registered_host):
    local.store.patch_account("qd90", retention_days=7)
    observe(local, ext="before-local-slot-replacement")
    local.host._flush_native()
    assert len(local.transport.outbound.sent) == 1
    original_path = local.host.state_path
    local.store.set_account_state("qd90", "stopped")
    local.store.ensure_account("qd91", "qidian", state="running", self_uid="10001")
    local.store.patch_account("qd91", retention_days=30)
    rebuilt = registered_host(local.owner, local.store.get_account('qd91'))
    assert rebuilt.state_path == original_path, "stable native identity must retain its existing ledger"
    msg = Message(account_id="qd91", channel="qidian", session=Session("qd91", "20002", "private"),
        dir="in", type="text", text=BODY, ts_ms=int(local.now[0] * 1000),
        source="qidian_db", ext_msg_id="after-local-slot-replacement")
    result = local.store.ingest(msg, now_ms=int(local.now[0] * 1000))
    msg.id = result.id
    rebuilt.observe(event="message", payload=message_payload(msg, late_after_s=60),
        account_id="qd91", event_id="ws-after-replacement", channel="qidian", source_seq=2)
    rebuilt._flush_native()
    assert len(rebuilt.bridge.adapters["oss"].outbound.sent) == 2, \
        "retention registration made the stopped historical slot shadow its valid replacement"
    with rebuilt.bridge.adapters["oss"].store.db() as db:
        assert db.execute("SELECT max(seq) FROM tx_event").fetchone()[0] == 2
        current_ids = [row[0] for row in db.execute("SELECT id,data FROM tx_event")
                       if json.loads(row[1])["session"]["id"] == "qd91:20002"]
    assert len(current_ids) == 1
    local.now[0] += 8 * DAY
    MaintenanceService(local.store, cfg=RetentionConfig(messages_days=30), data_dir=str(local.root),
        disk=FakeDisk(free=100000), clock=lambda: int(local.now[0] * 1000)).cleanup_once()
    assert local.store.get_message(msg.id) is not None
    with rebuilt.bridge.adapters["oss"].store.db() as db:
        assert BODY in db.execute("SELECT data FROM tx_event WHERE id=?", (current_ids[0],)).fetchone()[0], \
            "replacement source inherited the stopped slot's shorter retention setting"


def test_registry_redirect_is_rejected_before_constructor_writes_to_requested_database(local):
    local.store.ensure_account("qd91", "qidian", state="running", self_uid="10002")
    neighbor = local.owner._make_host(local.store.get_account("qd91"))
    records = {entry["value"]["account_id"]: entry for entry in
               local.store.settings_list_prefix("institution.retained_owner.")}
    assert set(records) == {"qd90", "qd91"}
    local.store.settings_set(records["qd90"]["key"], records["qd91"]["value"],
                             actor="synthetic-corrupt-owner-record")
    publication = local.transport.store.path
    foreign = local.root / "synthetic-unowned-publication.sqlite3"
    with sqlite3.connect(foreign) as db:
        db.execute("CREATE TABLE unrelated_history(body TEXT)")
        db.execute("INSERT INTO unrelated_history VALUES('synthetic-preserve-unowned')")
    foreign.chmod(0o600)
    os.replace(foreign, publication)
    before = publication.read_bytes()
    neighbor_path = neighbor.state_path
    neighbor_before = neighbor_path.read_bytes()
    with pytest.raises((ValueError, OSError)):
        local.owner._make_host(local.store.get_account("qd90"))
    assert publication.read_bytes() == before, \
        "wrong-key owner record allowed constructors to initialize an unverified database before rejection"
    with sqlite3.connect(publication) as db:
        assert list(db.execute("SELECT name FROM sqlite_master WHERE type='table'")) == [("unrelated_history",)]
    assert neighbor_path.read_bytes() == neighbor_before
