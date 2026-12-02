"""B6 opt-in QTrade-local retention; all real ledger paths, synthetic gateway.

Candidate API is intentionally confined to one missing-API gate. Other gates
run old readers/writers even before the API exists and expose concrete leaks.
Calling opt_in is the explicit QTrade owner act; default shared stays unchanged.
"""
from tests.tls_material import ready_collector
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from file_gateway_fakes import Gateway
from relay.file_gateway import GatewayAuth, FileGatewayError
from relay.gateway_paths import InstitutionKeys
from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ReceiverLedger

DAY = 86400
START = 1800000000
BODY = "SYNTHETIC-B6-PRIVATE-SHARED-BODY"


@pytest.fixture
def local(tmp_path):
    now = [START]
    gateway = Gateway()
    keys = InstitutionKeys.from_auth(GatewayAuth("synthetic-b6", b"0123456789abcdef"))
    binding = keys.binding("synthetic-wb", "synthetic-uid")
    port = ready_collector(InstitutionTransport(binding, gateway.client("down"), gateway.client("up"),
        tmp_path / "publication.db", role="collector", institution_owner=keys.owner_id,
        clock=lambda: now[0]))
    return SimpleNamespace(now=now, gateway=gateway, keys=keys, binding=binding, port=port)


def event(**changes):
    return {"event_id": "event-one", "peer_id": "synthetic-peer", "text": BODY,
            "direction": "in", "occurred_at": START, "ext_msg_id": "native-one", **changes}


def opt_in(local, deadlines=None, *, instance=None):
    """No fake cleanup: absent hook leaves genuine legacy behavior observable.

    _Store currently lacks binding; obtain it from its owning real transport.
    Scope identity is constructed here, never attached to a fake state machine.
    """
    target = instance or local.port.store
    b = local.binding
    scope = {"owner": "qtrade-local", "scope": target.scope,
             "owner_user_id": b.owner_user_id, "workbench_id": b.workbench_id,
             "account_uid": b.account_uid, "channel": b.channel}
    hook = getattr(target, "scrub_replica_bodies", None)
    if callable(hook):
        return hook(owner_scope=scope,
            source_deadlines=deadlines or {"event:event-one": START + 30 * DAY},
            now=local.now[0], limit=20)


def test_explicit_bound_scrub_api_is_available(local):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding)
    missing = [type(obj).__name__ for obj in (local.port.store, ledger)
               if not callable(getattr(obj, "scrub_replica_bodies", None))]
    assert not missing, f"B6 missing bound opt-in scrub API (absolute seconds): {missing}"


@pytest.mark.parametrize("table,column", [("ip_delivery", "blob"), ("tx_packet", "blob"),
                                         ("tx_event", "data")])
def test_owned_expired_publication_body_is_scrubbed_without_forging_ack(local, table, column):
    local.port.publish_event(event())
    with local.port.store.db() as db:
        before = tuple(db.execute("SELECT id,seq,original_hash FROM tx_event").fetchone())
    local.now[0] += 31 * DAY
    opt_in(local)
    with local.port.store.db() as db:
        assert tuple(db.execute("SELECT id,seq,original_hash FROM tx_event").fetchone()) == before
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0
        value = db.execute(f"SELECT {column} FROM {table}").fetchone()[0]
    if column == "blob":
        assert not value, f"{table} still retains decryptable expired body bytes"
    else:
        assert BODY not in value, f"{table} still retains expired plaintext"


def test_owned_old_snapshot_cannot_be_queued_again_with_refreshed_envelope(local):
    snapshot = event()
    local.port.queue_event(snapshot)
    local.now[0] += 31 * DAY
    opt_in(local)
    local.port.queue_event(snapshot)
    local.port.flush_events()
    assert local.gateway.queues["up.invalid"] == [], "stale snapshot resurrected as newly signed event"


def test_shared_default_keeps_historical_business_replay(local):
    local.port.queue_event(event())
    local.now[0] += 31 * DAY
    local.port.flush_events()
    [(name, blob)] = local.gateway.queues["up.invalid"]
    assert local.port.codec.unpack(blob)["payload"]["text"] == BODY
    with local.port.store.db() as db:
        assert db.execute("SELECT MAX(seq) FROM tx_event").fetchone()[0] == 1


def command(local, **changes):
    b = local.binding
    return {'kind': 'send_text', 'op': 'send_text', 'account_epoch': 0, "owner_user_id": b.owner_user_id, "account_uid": b.account_uid,
            "workbench_id": b.workbench_id, "command_id": "command-one",
            "peer_id": "synthetic-peer", "control_version": 1,
            "content_hash": "a" * 64, "text": BODY, "created_at": START,
            "expires_at": START + 120, "transport": "oss",
            "business_version": "2.2", "source_watermark": 0, **changes}


def receive_command(local):
    service = InstitutionTransport(local.binding, local.gateway.client("up"),
        local.gateway.client("down"), local.port.store.path.with_name("service.db"),
        role="service", institution_owner=local.keys.owner_id, clock=lambda: local.now[0])
    service.online_guard = lambda: True
    assert service.send(command(local))["status"] == "accepted"
    rows = local.port.poll()
    assert len(rows) == 1 and rows[0]["envelope"]["payload"]["text"] == BODY
    return rows[0]


@pytest.mark.parametrize("table,column", [("fg_download", "blob"), ("tx_message", "data")])
def test_owned_download_body_expires_without_ack_or_cursor_forgery(local, table, column):
    received = receive_command(local)
    with local.port.store.db() as db:
        before = [tuple(r) for r in db.execute("SELECT * FROM tx_source")]
        cursor = [tuple(r) for r in db.execute("SELECT * FROM tx_cursor")]
    local.now[0] += 8 * DAY
    opt_in(local, {"command:command-one": START + 7 * DAY})
    with local.port.store.db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM tx_source")] == before
        assert [tuple(r) for r in db.execute("SELECT * FROM tx_cursor")] == cursor
        assert db.execute("SELECT acked FROM tx_message").fetchone()[0] == 0
        value = db.execute(f"SELECT {column} FROM {table}").fetchone()[0]
    if column == "blob":
        assert not value, "destructively downloaded body survives forever in local journal"
    else:
        # Exercise the actual old reader, not only SQL inspection.
        pending = local.port.store.pending(local.port.stream)
        assert BODY not in json.dumps(pending), "pending() exposes expired command body"
        assert BODY not in value


def test_owned_publication_data_is_not_reissued_by_flush_publications(local):
    # Use the actual contacts producer, not an invented event/publication path.
    payload = {"account_uid": local.binding.account_uid,
               "contacts": [{"peer_id": "synthetic-peer", "name": BODY}]}
    local.gateway.forced_status = 503
    with pytest.raises(FileGatewayError):
        local.port.publish_contacts(payload)
    local.gateway.forced_status = None
    with local.port.store.db() as db:
        identity = db.execute("SELECT id FROM tx_publication").fetchone()[0]
    local.now[0] += 31 * DAY
    opt_in(local, {"manifest:" + identity: START + 30 * DAY})
    local.port.flush_publications()
    assert local.gateway.queues["up.invalid"] == [], "flush_publications re-signed expired body"
    with local.port.store.db() as db:
        row = db.execute("SELECT data,uploaded FROM tx_publication").fetchone()
    assert row[1] == 0, "content disposal must not pretend successful publication"
    assert BODY not in row[0]


def test_owned_retry_does_not_extend_short_source_deadline_from_last_attempt(local):
    local.port.publish_event(event())
    # The synthetic remote consumed its copy; retry sees an empty FIFO.
    local.gateway.queues["up.invalid"].clear()
    local.now[0] += 61
    opt_in(local, {"event:event-one": START + 60})
    local.port.retry_data()
    assert local.gateway.queues["up.invalid"] == [], "retry uses envelope/attempt age instead of source deadline"
    with local.port.store.db() as db:
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0


def test_receiver_unknown_keeps_identity_and_never_reexecutes_after_body_expiry(local):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding,
                            clock=lambda: local.now[0])
    cmd = command(local)
    calls = []
    def native(value):
        calls.append(value)
        return {"status": "unknown", "evidence": "synthetic-ambiguous-native"}
    assert ledger.execute(cmd, native)["status"] == "unknown"
    with ledger._db() as db:
        fingerprint = db.execute("SELECT fingerprint FROM rx_command").fetchone()[0]
    local.now[0] += 8 * DAY
    opt_in(local, {"command:command-one": START + 7 * DAY}, instance=ledger)
    assert ledger.execute(cmd, native)["status"] == "unknown"
    assert ledger.reconcile(cmd, lambda _: None)["status"] == "unknown"
    assert ledger.permission(cmd) is False and len(calls) == 1
    with ledger._db() as db:
        row = db.execute("SELECT fingerprint,status,command_json FROM rx_command").fetchone()
    assert row[0] == fingerprint and row[1] == "unknown"
    assert BODY not in row[2], "UNKNOWN must retain control proof without immortal command text"


def test_receiver_deferred_reader_cannot_return_expired_body_or_fake_published(local):
    ledger = ReceiverLedger(local.port.store.path.with_name("receiver.db"), local.binding,
                            clock=lambda: local.now[0])
    outbound = event(direction="out", role="human")
    assert ledger.stage_out(outbound, 1) == "ready"
    with ledger._db() as db:
        fence = [tuple(r) for r in db.execute("SELECT * FROM rx_manual_fence")]
        control = [tuple(r) for r in db.execute("SELECT * FROM rx_control")]
    local.now[0] += 31 * DAY
    opt_in(local, instance=ledger)
    ready = ledger.deferred_ready()
    with ledger._db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM rx_manual_fence")] == fence
        assert [tuple(r) for r in db.execute("SELECT * FROM rx_control")] == control
        assert db.execute("SELECT state FROM rx_deferred").fetchone()[0] != "published"
    assert BODY not in json.dumps(ready), "deferred_ready still republishes the expired native body"


def test_second_real_instance_with_held_snapshot_cannot_restore_expired_event(local):
    local.port.queue_event(event())
    stale = ready_collector(InstitutionTransport(local.binding, local.gateway.client("down"),
        local.gateway.client("up"), local.port.store.path, role="collector",
        institution_owner=local.keys.owner_id, clock=lambda: local.now[0]))
    read, resume = Event(), Event()
    def writer():
        with stale.store.db() as db:
            snapshot = json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])
        read.set()
        assert resume.wait(10), "test release was not signalled"
        stale.queue_event(snapshot)
        stale.flush_events()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(writer)
        try:
            assert read.wait(10), "real second instance did not read its snapshot"
            local.now[0] += 31 * DAY
            opt_in(local)
        finally:
            resume.set()
        future.result(timeout=10)
    assert local.gateway.queues["up.invalid"] == [], "second instance restored retired body from old snapshot"


def test_opt_in_does_not_touch_adjacent_scope_or_control_manifest(local):
    other_binding = local.keys.binding("synthetic-wb", "neighbor-uid")
    other = ready_collector(InstitutionTransport(other_binding, local.gateway.client("neighbor-down"),
        local.gateway.client("neighbor-up"), local.port.store.path, role="collector",
        institution_owner=local.keys.owner_id, clock=lambda: local.now[0]))
    other.publish_event(event(event_id="neighbor-event"))
    from relay.gateway_paths import CONTRACT
    local.port.publish_manifest({"contract": CONTRACT, "op": "data_ack", "items": []},
                                message_id="control-one")
    local.port.publish_event(event())
    def protected():
        with local.port.store.db() as db:
            return ([tuple(r) for r in db.execute("SELECT * FROM tx_event WHERE scope=?", (other.store.scope,))],
                    [tuple(r) for r in db.execute("SELECT * FROM tx_packet WHERE id='control-one'")],
                    [tuple(r) for r in db.execute("SELECT * FROM fg_identity")])
    before = protected()
    local.now[0] += 31 * DAY
    opt_in(local)
    assert protected() == before


def test_body_scrub_preserves_ambiguous_upload_and_next_source_sequence(local):
    local.gateway.lose_upload = True
    with pytest.raises(FileGatewayError):
        local.port.publish_event(event())
    with local.port.store.db() as db:
        unknown = [tuple(r) for r in db.execute("SELECT * FROM fg_upload")]
        assert unknown[0][2] == "UNKNOWN"
        old = tuple(db.execute("SELECT seq,original_hash FROM tx_event").fetchone())
    local.now[0] += 31 * DAY
    opt_in(local)
    with local.port.store.db() as db:
        assert [tuple(r) for r in db.execute("SELECT * FROM fg_upload")] == unknown
        assert tuple(db.execute("SELECT seq,original_hash FROM tx_event").fetchone()) == old
        assert db.execute("SELECT uploaded FROM tx_event_route").fetchone()[0] == 0
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0
    local.gateway.lose_upload = False
    seq = local.port.queue_event(event(event_id="event-two", ext_msg_id="native-two",
                                       occurred_at=local.now[0]))
    assert seq == 2, "body retirement must not reuse the old source sequence"
