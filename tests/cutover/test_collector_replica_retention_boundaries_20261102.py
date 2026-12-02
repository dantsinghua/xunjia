"""Independent B6 boundary batch: real ledgers/locks, tmp DBs, synthetic gateway.

The original frozen 15 gates remain untouched. SQL triggers inject storage
failure; no erasure algorithm or ledger state machine is replaced by a fake.
"""
from tests.tls_material import ready_collector
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import base64
import hashlib
import json
import multiprocessing
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from file_gateway_fakes import Gateway
from relay.gateway_paths import CONTRACT
from relay.protocol import ProtocolError
from server.institution_transport import InstitutionTransport
from server.receiver_ledger import ReceiverLedger, ReplicaExpired, account_lock
from test_collector_replica_retention_20261102 import local, event, command, START, DAY, BODY


BODY_COLUMNS = {"tx_event": "data", "tx_message": "data", "tx_publication": "data",
                "tx_packet": "blob", "ip_delivery": "blob", "fg_download": "blob",
                "rx_command": "command_json", "rx_deferred": "data"}


def scope(obj):
    b = obj.binding
    return dict(owner="qtrade-local", scope=obj.scope, owner_user_id=b.owner_user_id,
                workbench_id=b.workbench_id, account_uid=b.account_uid, channel=b.channel)


def scrub(obj, deadlines, now, limit=100):
    result = obj.scrub_replica_bodies(owner_scope=scope(obj), source_deadlines=deadlines,
                                     now=now, limit=limit)
    assert set(result) == {"scrubbed", "deferred", "unverified"}
    assert all(type(n) is int and n >= 0 for n in result.values())
    assert result["scrubbed"] <= limit
    return result


def snapshot(path, *, controls=False):
    """All rows in one explicitly supplied test DB; no runtime DB discovery."""
    with sqlite3.connect(path) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        result = {}
        for table in tables:
            if controls and table in {"replica_deadline", "replica_scan", "replica_policy", "replica_provenance"}:
                continue
            columns = [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]
            if controls:
                columns = [c for c in columns if c != BODY_COLUMNS.get(table)]
            projection = ",".join('"' + c + '"' for c in columns)
            result[table] = list(db.execute(f'SELECT {projection} FROM "{table}" ORDER BY rowid'))
        return result


def bodies(path):
    with sqlite3.connect(path) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {(table, rowid): value for table, column in BODY_COLUMNS.items() if table in tables
                for rowid, value in db.execute(f"SELECT rowid,{column} FROM {table}")}


def remaining(path):
    return sum(bool(value) and (not isinstance(value, str) or
               not json.loads(value).get("_replica_expired")) for value in bodies(path).values())


def reopened(local):
    return ready_collector(InstitutionTransport(local.binding, local.gateway.client("down"), local.gateway.client("up"),
        local.port.store.path, role="collector", institution_owner=local.keys.owner_id,
        clock=lambda: local.now[0]))


def receiver(local, binding=None):
    return ReceiverLedger(local.port.store.path.with_name("receiver.db"), binding or local.binding,
                          clock=lambda: local.now[0])


def unknown(_):
    return {"status": "unknown", "evidence": "synthetic-unresolved-native"}


def chunk(sha, position, count):
    return {"contract": CONTRACT, "op": "media_chunk", "sha256": sha, "size": count,
            "position": position, "chunks": count, "data": base64.b64encode(b"x").decode()}


def test_actual_total_budget_bounds_media_fanout_and_rounds_finish(local):
    count = 37
    sha = hashlib.sha256(b"x" * count).hexdigest()
    deadlines = {}
    for i in range(count):
        identity = f"chunk-{i}"
        local.port.publish_manifest(chunk(sha, i, count), message_id=identity)
        deadlines["manifest:" + identity] = START + 10
    path = local.port.store.path
    assert remaining(path) == count * 2  # real packet + reliable-delivery blob
    control = snapshot(path, controls=True)
    local.now[0] += 11
    total = 0
    for _ in range(30):
        before = bodies(path)
        result = scrub(local.port.store, deadlines, local.now[0], limit=7)
        after = bodies(path)
        changed = sum(before[k] != after[k] for k in before)
        assert changed == result["scrubbed"] <= 7, "limit must count physical replicas across tables"
        total += changed
        if remaining(path) == 0:
            break
    assert remaining(path) == 0 and total == count * 2, "bounded rounds must finish all child replicas"
    assert snapshot(path, controls=True) == control


def test_receiver_budget_is_shared_between_commands_and_deferred_rows(local):
    ledger = receiver(local)
    deadlines = {}
    for i in range(7):
        cmd = command(local, command_id=f"cmd-{i}", peer_id=f"peer-{i}")
        assert ledger.execute(cmd, unknown)["status"] == "unknown"
        outbound = event(event_id=f"out-{i}", peer_id=f"human-{i}", direction="out", role="human")
        assert ledger.stage_out(outbound, 1) == "ready"
        deadlines.update({f"command:cmd-{i}": START + 10, f"event:out-{i}": START + 10})
    control = snapshot(ledger.path, controls=True)
    local.now[0] += 11
    total = 0
    for _ in range(12):
        before = bodies(ledger.path)
        result = scrub(ledger, deadlines, local.now[0], limit=3)
        after = bodies(ledger.path)
        changed = sum(before[k] != after[k] for k in before)
        assert changed == result["scrubbed"] <= 3
        total += changed
        if not remaining(ledger.path):
            break
    assert total == 14 and remaining(ledger.path) == 0
    assert snapshot(ledger.path, controls=True) == control


def test_scan_moves_past_unmapped_live_prefix_to_later_expired_source(local):
    for i in range(25):
        local.port.queue_event(event(event_id=f"live-{i}", ext_msg_id=f"native-{i}"))
    local.port.queue_event(event(event_id="last-expired", ext_msg_id="native-last"))
    local.now[0] += 11
    total = unverified = 0
    for _ in range(22):
        result = scrub(local.port.store, {"event:last-expired": START + 10}, local.now[0], limit=3)
        total += result["scrubbed"]
        unverified += result["unverified"]
        if total == 2:
            break
    assert total == 2 and unverified > 0, "unmapped prefix must not starve later eligible replicas"
    with local.port.store.db() as db:
        live = db.execute("SELECT data FROM tx_event WHERE id='live-0'").fetchone()[0]
        assert BODY in live
        assert db.execute("SELECT MAX(seq) FROM tx_event").fetchone()[0] == 26


@pytest.mark.parametrize("kind", ["transport", "receiver"])
def test_forged_owner_is_rejected_before_any_deadline_or_body_write(local, kind):
    obj = local.port.store if kind == "transport" else receiver(local)
    if kind == "transport":
        local.port.queue_event(event())
    else:
        obj.execute(command(local), unknown)
    before = snapshot(obj.path)
    forged = {**scope(obj), "owner_user_id": "foreign-owner"}
    with pytest.raises(ProtocolError, match="REPLICA_OWNER_SCOPE_MISMATCH"):
        obj.scrub_replica_bodies(owner_scope=forged,
            source_deadlines={"event:event-one": START - 1, "command:command-one": START - 1},
            now=START, limit=100)
    assert snapshot(obj.path) == before


def test_receiver_same_scope_other_owner_command_and_deferred_remain_exact(local):
    ours = receiver(local)
    foreign_binding = replace(local.binding, owner_user_id="synthetic-foreign-owner")
    foreign = receiver(local, foreign_binding)
    assert foreign.scope == ours.scope
    foreign_cmd = command(local, owner_user_id=foreign_binding.owner_user_id, command_id="foreign-command")
    foreign.execute(foreign_cmd, unknown)
    foreign.stage_out(event(event_id="foreign-event", direction="out", role="human"), 1)
    before = snapshot(ours.path)
    result = scrub(ours, {"command:foreign-command": START - 1,
                          "event:foreign-event": START - 1}, START)
    assert result["scrubbed"] == 0 and result["unverified"] >= 2
    after = snapshot(ours.path)
    assert {k: after[k] for k in before} == before, "same scope is not proof of same owner"


def test_no_opt_in_reopen_keeps_default_shared_historical_bodies(local):
    local.port.queue_event(event())
    ledger = receiver(local)
    ledger.execute(command(local), unknown)
    tx_before, rx_before = snapshot(local.port.store.path), snapshot(ledger.path)
    local.now[0] += 90 * DAY
    port2, rx2 = reopened(local), receiver(local)
    assert snapshot(port2.store.path) == tx_before
    assert snapshot(rx2.path) == rx_before
    port2.flush_events()
    assert len(local.gateway.queues["up.invalid"]) == 1


@pytest.mark.parametrize("kind", ["transport", "receiver"])
def test_deadline_shortening_survives_reopen_and_later_extension_cannot_resurrect(local, kind):
    if kind == "transport":
        local.port.queue_event(event())
        obj, source = local.port.store, "event:event-one"
    else:
        obj, source = receiver(local), "command:command-one"
        obj.execute(command(local), unknown)
    assert scrub(obj, {source: START + 100}, START)["scrubbed"] == 0
    scrub(obj, {source: START + 50}, START)
    scrub(obj, {source: START + 200}, START)
    obj = reopened(local).store if kind == "transport" else receiver(local)
    with sqlite3.connect(obj.path) as db:
        assert db.execute("SELECT deadline,retired FROM replica_deadline WHERE source=?", (source,)).fetchone() == (START + 50, 0)
    local.now[0] += 51
    assert scrub(obj, {}, local.now[0])["scrubbed"] > 0
    scrub(obj, {source: START + 500}, local.now[0])
    with sqlite3.connect(obj.path) as db:
        assert db.execute("SELECT deadline,retired FROM replica_deadline WHERE source=?", (source,)).fetchone() == (START + 50, 1)
    assert remaining(obj.path) == 0
    if kind == "transport":
        port2 = reopened(local)
        assert port2.queue_event(event()) is None
        port2.flush_events()
        assert local.gateway.queues["up.invalid"] == []
    else:
        assert obj.execute(command(local), lambda _: pytest.fail("retired command reexecuted"))["status"] == "unknown"


@pytest.mark.parametrize("fault_table", ["tx_packet", "replica_deadline", "replica_scan"])
def test_sql_failure_rolls_back_bodies_deadlines_retired_and_scan_cursor(local, fault_table):
    local.port.publish_event(event())
    local.port.store.stage("synthetic-stream", "epoch", 1, local.port._event_envelope(event()))
    scrub(local.port.store, {"event:event-one": START + 100}, START)
    before = snapshot(local.port.store.path)
    with local.port.store.db() as db:
        db.execute(f"CREATE TRIGGER b6_fail AFTER UPDATE ON {fault_table} "
                   "BEGIN SELECT RAISE(ABORT,'synthetic-b6-write-fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-b6-write-fault"):
        scrub(local.port.store, {"event:new-deadline": START - 1,
                                 "event:event-one": START - 1}, START)
    assert snapshot(local.port.store.path) == before, "body/retired/deadline/scan/source cursor must share rollback"
    with local.port.store.db() as db:
        db.execute("DROP TRIGGER b6_fail")
    assert scrub(local.port.store, {"event:event-one": START - 1}, START)["scrubbed"] > 0


def test_receiver_second_table_failure_rolls_back_first_body_and_all_retirement_state(local):
    ledger = receiver(local)
    ledger.execute(command(local), unknown)
    ledger.stage_out(event(direction="out", role="human"), 1)
    deadlines = {"command:command-one": START + 100, "event:event-one": START + 100}
    scrub(ledger, deadlines, START)
    before = snapshot(ledger.path)
    with ledger._db() as db:
        db.execute("CREATE TRIGGER b6_fail AFTER UPDATE ON rx_deferred "
                   "BEGIN SELECT RAISE(ABORT,'synthetic-rx-write-fault'); END")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic-rx-write-fault"):
        scrub(ledger, {key: START - 1 for key in deadlines}, START)
    assert snapshot(ledger.path) == before


def _stale_process(path, binding, owner, pipe):
    """Fresh Python process, real second instance, only a synthetic gateway."""
    try:
        gateway = Gateway()
        port = ready_collector(InstitutionTransport(binding, gateway.client("down"), gateway.client("up"),
            path, role="collector", institution_owner=owner, clock=lambda: START + 31 * DAY))
        with port.store.db() as db:
            old = json.loads(db.execute("SELECT data FROM tx_event").fetchone()[0])
        pipe.send("snapshot-read")
        if not pipe.poll(10):
            raise AssertionError("parent did not release child")
        assert pipe.recv() == "resume"
        seq = port.queue_event(old)
        port.flush_events()
        pipe.send(("done", seq, len(gateway.queues["up.invalid"])))
    except BaseException as exc:
        pipe.send(("error", type(exc).__name__, str(exc)))
    finally:
        pipe.close()


def test_fresh_process_holding_old_snapshot_observes_committed_retirement(local):
    local.port.queue_event(event())
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_stale_process,
        args=(str(local.port.store.path), local.binding, local.keys.owner_id, child))
    process.start()
    child.close()
    try:
        assert parent.poll(10) and parent.recv() == "snapshot-read"
        local.now[0] += 31 * DAY
        scrub(local.port.store, {"event:event-one": START + 30 * DAY}, local.now[0])
        parent.send("resume")
        assert parent.poll(10), "child blocked after retirement"
        assert parent.recv() == ("done", None, 0)
        process.join(10)
        assert process.exitcode == 0
    finally:
        parent.close()
        if process.is_alive():
            process.terminate()  # Only this test-created process handle.
            process.join(10)


def test_publish_holds_owner_lock_until_gateway_upload_finishes_before_cleanup(local, monkeypatch):
    stale = reopened(local)
    entered, release, cleanup_entered = Event(), Event(), Event()
    original = local.port.outbound.upload
    def upload(name, blob):
        entered.set()
        assert release.wait(10), "test did not release synthetic upload"
        return original(name, blob)
    monkeypatch.setattr(local.port.outbound, "upload", upload)
    def cleanup():
        cleanup_entered.set()
        return scrub(stale.store, {"event:event-one": START + 10}, START + 11)
    with ThreadPoolExecutor(max_workers=2) as pool:
        publication = pool.submit(local.port.publish_event, event())
        try:
            assert entered.wait(10)
            with pytest.raises(BlockingIOError):
                with account_lock(local.port.store.path, local.binding, blocking=False):
                    pass
            cleaning = pool.submit(cleanup)
            assert cleanup_entered.wait(10)
            assert not cleaning.done()
        finally:
            release.set()
        assert publication.result(timeout=10) == 1
        assert cleaning.result(timeout=10)["scrubbed"] == 3
    assert remaining(local.port.store.path) == 0
    with local.port.store.db() as db:
        assert db.execute("SELECT uploaded FROM tx_event_route").fetchone()[0] == 1
        assert db.execute("SELECT acked FROM ip_delivery").fetchone()[0] == 0


def test_cleanup_winning_first_rejects_old_prebuilt_packet_before_gateway_io(local):
    local.port.queue_event(event())
    data = local.port._event_envelope(event())
    with local.port.store.db() as db:
        blob = bytes(db.execute("SELECT blob FROM tx_packet").fetchone()[0])
    stale = reopened(local)
    local.now[0] += 31 * DAY
    scrub(local.port.store, {"event:event-one": START + 30 * DAY}, local.now[0])
    before = list(local.gateway.calls)
    with pytest.raises(ReplicaExpired):
        stale._publish(data, blob)
    assert local.gateway.calls == before


def test_unmapped_same_hash_media_and_spool_are_not_owned_by_expired_neighbor(local):
    sha = hashlib.sha256(b"xx").hexdigest()
    spool = local.port.store.path.parent / "native-media" / sha
    spool.parent.mkdir()
    spool.write_bytes(b"xx")
    for name in ("expired-manifest", "unmapped-neighbor"):
        local.port.publish_manifest(chunk(sha, 0, 2), message_id=name)
    with local.port.store.db() as db:
        neighbor = tuple(db.execute("SELECT blob,fingerprint,acked FROM ip_delivery WHERE id='unmapped-neighbor'").fetchone())
    local.now[0] += 31 * DAY
    result = scrub(local.port.store, {"manifest:expired-manifest": START + 10,
                                     "event:unrelated-source": START + 10}, local.now[0])
    assert result["scrubbed"] == 2 and result["unverified"] >= 2
    with local.port.store.db() as db:
        assert tuple(db.execute("SELECT blob,fingerprint,acked FROM ip_delivery WHERE id='unmapped-neighbor'").fetchone()) == neighbor
    assert spool.read_bytes() == b"xx", "shared transport must not guess spool ownership/expiry from hash"


def test_mapped_control_and_unknown_manifest_ops_are_not_body_retirement_targets(local):
    for identity, op in (("ack-control", "data_ack"), ("future-control", "future_unknown_op")):
        local.port.publish_manifest({"contract": CONTRACT, "op": op, "items": []}, message_id=identity)
    before = snapshot(local.port.store.path, controls=True)
    old_bodies = bodies(local.port.store.path)
    result = scrub(local.port.store, {"manifest:ack-control": START - 1,
                                     "manifest:future-control": START - 1}, START)
    assert result["scrubbed"] == 0
    assert bodies(local.port.store.path) == old_bodies
    assert snapshot(local.port.store.path, controls=True) == before


def test_scrubbed_receiver_still_answers_wire_query_reconcile_and_permission_without_native(local):
    ledger = receiver(local)
    cmd = command(local)
    assert ledger.execute(cmd, unknown)["status"] == "unknown"
    cancelled = command(local, command_id="cancelled-control", peer_id="other-peer")
    ledger.cancel(cancelled)
    with ledger._db() as db:
        tomb = list(map(tuple, db.execute("SELECT * FROM rx_tombstone")))
        proof = tuple(db.execute("SELECT fingerprint,status,evidence FROM rx_command WHERE command_id='command-one'").fetchone())
    scrub(ledger, {"command:command-one": START - 1}, START)
    def forbidden(_):
        pytest.fail("retired native callback must not run")
    query = local.port.codec.pack(local.port._command(cmd, "query"))
    assert ledger.receive(query, local.port.codec, forbidden, forbidden)["status"] == "unknown"
    assert ledger.reconcile(cmd, forbidden)["status"] == "unknown"
    assert ledger.execute(cmd, forbidden)["status"] == "unknown"
    assert ledger.permission(cmd) is False
    with ledger._db() as db:
        assert list(map(tuple, db.execute("SELECT * FROM rx_tombstone"))) == tomb
        assert tuple(db.execute("SELECT fingerprint,status,evidence FROM rx_command WHERE command_id='command-one'").fetchone()) == proof
        assert BODY not in db.execute("SELECT command_json FROM rx_command WHERE command_id='command-one'").fetchone()[0]


def test_inflight_native_echo_on_event_loop_does_not_wait_for_execute_owner_lock(local):
    """Collector thread waits for the loop; the loop must not wait for that thread.

    A one-second native Future timeout breaks a bad lock cycle deterministically.
    No test watchdog needs to run on the potentially blocked event loop.
    """
    import asyncio
    import concurrent.futures
    import threading
    import time

    ledger = receiver(local)
    cmd = command(local)
    outbound = event(direction="out", ext_msg_id="synthetic-native-echo")
    trace = []
    futures = []
    origin = time.monotonic()
    def mark(name):
        trace.append((name, threading.get_ident(), round(time.monotonic() - origin, 6)))

    async def run():
        loop = asyncio.get_running_loop()
        pulse = asyncio.Event()
        async def echo_on_loop():
            mark("loop_echo_enter")
            loop.call_soon(lambda: (mark("loop_pulse"), pulse.set()))
            state = ledger.stage_out(dict(outbound), 5)
            mark("loop_stage_out_return")
            # The independent loop callback must also run before native returns.
            await pulse.wait()
            return state

        def native(_):
            mark("native_enter_with_execute_lock")
            future = asyncio.run_coroutine_threadsafe(echo_on_loop(), loop)
            futures.append(future)
            try:
                state = future.result(timeout=1)
            except concurrent.futures.TimeoutError:
                mark("native_timeout_waiting_for_loop")
                raise
            assert state == "waiting", "inflight echo must remain unresolved until native result"
            mark("native_confirmed_sent")
            return {"status": "sent", "evidence": "synthetic-confirmed-native-echo",
                    "native_id": "synthetic-native-echo"}

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = await loop.run_in_executor(pool, ledger.execute, cmd, native)
            # Drain the echo even on the RED branch: no orphan task/thread remains.
            await asyncio.gather(*(asyncio.wrap_future(f) for f in futures))
        return result

    result = asyncio.run(run())
    names = [name for name, _, _ in trace]
    print("B6_ECHO_LOCK_TRACE", json.dumps({"trace": trace, "result": result}, sort_keys=True))
    assert result["status"] == "sent", f"confirmable native send degraded to UNKNOWN; trace={trace!r}"
    assert "native_timeout_waiting_for_loop" not in names
    assert names.index("loop_pulse") < names.index("native_confirmed_sent")
    assert trace[0][1] != next(tid for name, tid, _ in trace if name == "loop_echo_enter")
    assert ledger.command_for_native("synthetic-native-echo", "synthetic-peer") == cmd["command_id"]


def test_late_echo_snapshot_cannot_restore_body_after_other_instance_cleanup_commits(local):
    """The fix for the loop lock must retain transactional stale-echo fencing."""
    import asyncio
    import time

    ledger = receiver(local)
    other = receiver(local)
    outbound = event(direction="out", role="human")
    ledger.stage_out(dict(outbound), 5)
    before = snapshot(ledger.path, controls=True)
    read, resume = Event(), Event()
    trace = []
    origin = time.monotonic()
    def mark(name):
        trace.append((name, round(time.monotonic() - origin, 6)))

    async def run():
        loop = asyncio.get_running_loop()
        async def echo_on_loop(old):
            mark("loop_stale_echo_enter")
            state = ledger.stage_out(old, 5)
            mark("loop_stale_echo_return")
            return state

        def delayed_echo():
            with ledger._db() as db:
                old = json.loads(db.execute("SELECT data FROM rx_deferred").fetchone()[0])
            mark("old_snapshot_read")
            read.set()
            assert resume.wait(10), "test did not release held echo"
            return asyncio.run_coroutine_threadsafe(echo_on_loop(old), loop).result(timeout=1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            echo = loop.run_in_executor(pool, delayed_echo)
            try:
                assert await asyncio.to_thread(read.wait, 10)
                local.now[0] += 31 * DAY
                result = await asyncio.to_thread(scrub, other,
                    {"event:event-one": START + 30 * DAY}, local.now[0])
                assert result["scrubbed"] == 1
                mark("cleanup_committed")
            finally:
                resume.set()
            await echo

    asyncio.run(run())
    print("B6_ECHO_CLEANUP_TRACE", json.dumps(trace))
    names = [name for name, _ in trace]
    assert names.index("old_snapshot_read") < names.index("cleanup_committed") < names.index("loop_stale_echo_enter")
    assert snapshot(ledger.path, controls=True) == before
    assert ledger.deferred_ready() == []
    with ledger._db() as db:
        body = db.execute("SELECT data FROM rx_deferred").fetchone()[0]
    assert BODY not in body, "late echo restored an expired body after cleanup committed"


@pytest.mark.parametrize("target", ["tx_source", "delivery_ack", "upload_unknown", "receiver_unknown"])
def test_control_snapshot_still_detects_specific_control_fact_corruption(local, target):
    """Negative controls for the exact metadata exclusion, not a product mutation."""
    from relay.file_gateway import FileGatewayError
    from test_collector_replica_retention_20261102 import receive_command
    if target == "receiver_unknown":
        obj = receiver(local)
        assert obj.execute(command(local), unknown)["status"] == "unknown"
        path, table = obj.path, "rx_command"
        mutation = "UPDATE rx_command SET status='sent'"
    else:
        obj = local.port.store
        path = local.port.store.path
        if target == "tx_source":
            receive_command(local)
            table, mutation = "tx_source", "UPDATE tx_source SET position=position+1"
        elif target == "delivery_ack":
            local.port.publish_event(event())
            table, mutation = "ip_delivery", "UPDATE ip_delivery SET acked=1"
        else:
            local.gateway.lose_upload = True
            with pytest.raises(FileGatewayError):
                local.port.publish_event(event())
            table, mutation = "fg_upload", "UPDATE fg_upload SET state='UPLOADED'"
    scrub(obj, {}, START)
    assert "replica_policy" in snapshot(path) and "replica_provenance" in snapshot(path)
    before = snapshot(path, controls=True)
    assert before[table], "negative control needs a real persisted fact"
    with sqlite3.connect(path) as db:
        db.execute(mutation)
    after = snapshot(path, controls=True)
    with pytest.raises(AssertionError):
        assert after == before
    assert {name for name in before if before[name] != after[name]} == {table}


def test_full_snapshot_keeps_lifecycle_metadata_for_transaction_failure_checks(local):
    scrub(local.port.store, {"event:event-one": START + DAY}, START)
    local.port.publish_event(event())
    before = snapshot(local.port.store.path)
    assert before["replica_policy"] and before["replica_provenance"]
    with local.port.store.db() as db:
        db.execute("UPDATE replica_provenance SET body_digest='synthetic-invalid-digest'")
    after = snapshot(local.port.store.path)
    assert before != after
    assert {name for name in before if before[name] != after[name]} == {"replica_provenance"}
