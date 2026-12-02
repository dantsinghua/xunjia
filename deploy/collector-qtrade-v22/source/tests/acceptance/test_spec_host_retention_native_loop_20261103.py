"""Native execution must not deadlock with event-loop capture and local cleanup."""
import asyncio
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
import time

import pytest

from qtrade_agent.ossbox import retention
from test_spec_replica_depth_20261102 import local, observe, START, BODY


@pytest.mark.parametrize("background_cleanup", [False, True])
def test_inflight_native_callback_can_import_event_without_retention_lock_cycle(local, monkeypatch, background_cleanup):
    ledger = local.host.ledger
    binding = ledger.binding
    command = {"kind": "send_text", "op": "send_text", "account_epoch": local.host.port.identity_epoch, "owner_user_id": binding.owner_user_id, "account_uid": binding.account_uid,
        "workbench_id": binding.workbench_id, "command_id": "synthetic-host-loop-command",
        "peer_id": "synthetic-peer", "control_version": 1, "content_hash": "a" * 64,
        "text": BODY, "created_at": START, "expires_at": START + 120,
        "transport": "oss", "business_version": "2.2", "source_watermark": 0}
    trace, echoes, cleanups = [], [], []
    cleanup_at_receiver = Event()
    original = retention.scrub_retained_replicas
    origin = time.monotonic()

    def mark(name):
        trace.append((name, round(time.monotonic() - origin, 6)))

    def observed_cleanup(**kwargs):
        if str(kwargs["path"]).endswith("receiver.sqlite3"):
            cleanup_at_receiver.set()
        return original(**kwargs)

    if background_cleanup:
        monkeypatch.setattr(retention, "scrub_retained_replicas", observed_cleanup)

    async def run():
        loop = asyncio.get_running_loop()
        pulse = asyncio.Event()

        async def capture_on_loop():
            mark("loop_capture_enter")
            loop.call_soon(lambda: (mark("loop_pulse"), pulse.set()))
            observe(local, ext="captured-during-native-callback")
            mark("loop_capture_return")
            await pulse.wait()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            def native(_):
                mark("native_enter_with_receiver_lock")
                if background_cleanup:
                    cleanups.append(pool.submit(local.host.retention_owner.cleanup, START * 1000))
                    assert cleanup_at_receiver.wait(5), "cleanup never reached the real receiver boundary"
                future = asyncio.run_coroutine_threadsafe(capture_on_loop(), loop)
                echoes.append(future)
                try:
                    assert future.result(timeout=2) is True
                except concurrent.futures.TimeoutError:
                    mark("native_timed_out_waiting_for_loop")
                    raise
                mark("native_confirmed_sent")
                return {"status": "sent", "evidence": "synthetic-confirmed-native-callback"}

            result = await loop.run_in_executor(pool, ledger.execute, command, native)
            # The worker timeout releases the native lock even on RED; drain
            # the real callbacks and cleanup so no test-owned work is orphaned.
            await asyncio.gather(*(asyncio.wrap_future(f) for f in echoes + cleanups))
            return result

    result = asyncio.run(run())
    print("HOST_NATIVE_RETENTION_LOCK_TRACE", json.dumps({"trace": trace, "status": result["status"]}))
    names = [name for name, _ in trace]
    assert result["status"] == "sent", "confirmable native work was degraded to UNKNOWN by retention locking"
    assert "native_timed_out_waiting_for_loop" not in names
    assert names.index("loop_pulse") < names.index("native_confirmed_sent")
