"""Two concurrent closes must both wait until the outstanding store call finishes."""
import asyncio
from contextlib import nullcontext
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from collector.bond_dictionary import DictionaryWorker


@pytest.mark.parametrize('backend_fails', [False, True])
def test_both_close_callers_wait_for_the_store_thread(backend_fails):
    async def exercise():
        entered, release, finished = Event(), Event(), Event()

        def ping(*, reconnect):
            entered.set()
            try:
                assert release.wait(5)
                if backend_fails:
                    raise OSError('synthetic store failure')
            finally:
                finished.set()

        cursor = SimpleNamespace(execute=lambda *_: None, fetchall=lambda: [])
        store = SimpleNamespace(_lock=Lock(), conn=SimpleNamespace(ping=ping, cursor=lambda: nullcontext(cursor)))
        worker = DictionaryWorker(SimpleNamespace(resolve=lambda _: []), store)
        runner = worker.start()
        assert worker.start() is runner
        try:
            for _ in range(400):
                if entered.is_set():
                    break
                await asyncio.sleep(.005)
            assert entered.is_set()
            first = asyncio.create_task(worker.close())
            for _ in range(8):
                await asyncio.sleep(0)
            second = asyncio.create_task(worker.close())
            for _ in range(8):
                await asyncio.sleep(0)
            premature = (first.done(), second.done(), finished.is_set())
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=4)
        assert premature == (False, False, False)
        assert finished.is_set() and runner.done()
        assert not worker.enqueue(99)
        await worker.close()

    asyncio.run(exercise())
