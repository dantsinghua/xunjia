"""A closed generation cannot create workers, apply a context, or acknowledge renewal."""
import asyncio
from contextlib import suppress
from types import SimpleNamespace
import threading

import pytest

from qtrade_agent.ossbox import institution
from relay.gateway_paths import CONTRACT, InstitutionKeys
from relay.protocol import ProtocolError
from server.receiver_ledger import account_lock

PAIR = ('native-slot','1234567')
PAYLOAD = {'payload':{'contract':CONTRACT,'op':'activate_context','context_id':'fixture-context',
                       'context_version':1,'renewal_challenge':'a'*32}}


class LocalHost:
    def __init__(self, level, release=None):
        self.level=level
        self.release=release
        self.entered=asyncio.Event()
        self._active=self._intake_ok=False
        self._worker=None
        self.activated=[]
        self.acks=[]
        self.bridge=SimpleNamespace(adapters={'oss':SimpleNamespace(
            store=SimpleNamespace(source_highwater=2),publish_manifest=self.acks.append)})
        self.ledger=SimpleNamespace(binding=SimpleNamespace(channel='qidian'),activate_context=self.activate)

    async def start(self):
        self.entered.set()
        if self.release:await self.release.wait()
        self._active=self._intake_ok=True

    async def stop(self):
        self._active=False
        if self._worker:await asyncio.shield(self._worker)

    def activate(self,identity,version,**_):
        self.activated.append(identity)
        return {'context_id':identity,'context_version':version}


def build(tmp, factory):
    keys=InstitutionKeys('inst','inst',b'x'*32,b'y'*32)
    row={'id':PAIR[0],'self_uid':PAIR[1],'channel':'qidian','state':'running'}
    settings=SimpleNamespace(workbench_id='workbench',saved=lambda:None,view=lambda:{'workbench_name':'test'})
    c=institution.InstitutionCollectorHost(store=SimpleNamespace(list_accounts=lambda channel:[row] if channel=='qidian' else []),
        bus=None,loop=asyncio.get_running_loop(),keys=keys,config={'workbench_name':'test','contract':CONTRACT},
        settings=settings,data_dir=tmp,legacy_inbox_disabled=lambda:True,host_factory=factory,
        client_factory=lambda _:None,friends_provider=lambda _:[],organization_provider=lambda _: {})
    c.publisher.directory=lambda rows:None
    async def idle():
        while c.active:await asyncio.sleep(.001)
    c._presence_loop=c._contacts_loop=idle
    return c


def held(c):
    with pytest.raises(BlockingIOError):
        with account_lock(c.root/'collector-worker',c.keys.binding(c.workbench,'directory'),blocking=False):
            pytest.fail('another worker acquired the draining lease')


def test_slow_start_cannot_revive_host_and_stop_is_joinable(tmp_path,monkeypatch):
    monkeypatch.setattr(institution,'STOP_TIMEOUT_SECONDS',.03)
    async def scenario():
        release=asyncio.Event()
        first=LocalHost('first',release);second=LocalHost('second')
        pending=iter([first,second]);c=build(tmp_path,lambda _:next(pending))
        starting=asyncio.create_task(c.start())
        await first.entered.wait()
        lease=c._lease
        results = await asyncio.gather(c.stop(), c.stop(), return_exceptions=True)
        assert all(isinstance(result, asyncio.TimeoutError) for result in results)
        assert c.settings.state=='stopping' and not c.active
        held(c)
        with pytest.raises(RuntimeError,match='STOP_IN_PROGRESS'):
            await c.start()
        with pytest.raises(ProtocolError):
            c._sync_request(lease,PAIR,first,PAYLOAD)
        release.set()
        with pytest.raises(RuntimeError,match='START_INTERRUPTED'):await starting
        await asyncio.wait_for(asyncio.shield(c._stop_task),1)
        assert not first._active and c.settings.state=='stopped' and not c.hosts
        await c.start()
        with pytest.raises(ProtocolError):c._sync_request(lease,PAIR,first,PAYLOAD)
        assert c.hosts[PAIR] is second and not first.activated
        c._sync_request(c._lease,PAIR,second,PAYLOAD)
        assert second.acks[0]['renewal_challenge']=='a'*32 and len(second.activated)==1
        await c.stop()
    asyncio.run(scenario())


def test_stopping_during_context_write_never_publishes_late_ack(tmp_path,monkeypatch):
    monkeypatch.setattr(institution,'STOP_TIMEOUT_SECONDS',.03)
    async def scenario():
        host=LocalHost('old');c=build(tmp_path,lambda _:host);await c.start()
        entered=threading.Event();release=threading.Event()
        def paused(*args,**kwargs):
            entered.set()
            if not release.wait(2):raise TimeoutError()
            return host.activate(*args,**kwargs)
        host.ledger.activate_context=paused
        async def receive():
            with suppress(ProtocolError):
                await asyncio.to_thread(c._sync_request,c._lease,PAIR,host,PAYLOAD)
        host._worker=asyncio.create_task(receive())
        assert await asyncio.to_thread(entered.wait,1)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await c.stop()
            assert c.settings.state=='stopping'
            held(c)
        finally:release.set()
        await asyncio.wait_for(asyncio.shield(c._stop_task),1)
        assert not host.acks and c.settings.state=='stopped'
    asyncio.run(scenario())


def test_native_call_can_outlive_worker_but_not_its_institution_lease(tmp_path,monkeypatch):
    monkeypatch.setattr(institution,'STOP_TIMEOUT_SECONDS',.03)
    async def scenario():
        completed=asyncio.Event()
        host=object.__new__(institution.InstitutionAccountHost)
        host._active=host._intake_ok=True;host._worker=None;host._wake=asyncio.Event()
        host._tick_lock = asyncio.Lock()
        host.bridge = SimpleNamespace(native_quiescent=completed.is_set)
        async def start():
            host._active=True
        host.start=start
        c=build(tmp_path,lambda _:host)
        await c.start()
        with pytest.raises(asyncio.TimeoutError):
            await c.stop()
        assert c.settings.state=='stopping' and not host._active
        held(c)
        completed.set()
        await asyncio.wait_for(asyncio.shield(c._stop_task),1)
        assert c.settings.state=='stopped' and c._lease is None
    asyncio.run(scenario())
