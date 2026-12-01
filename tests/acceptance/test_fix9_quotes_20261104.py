"""Q1-Q6: real probe/session/control with synthetic IO, never external traffic."""
import asyncio
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from collector import managed_session as managed, qb_ws
from collector.qb_gateway import QuoteAuthenticationError
from server.quote_control import QuoteControl
from server.quote_credentials import save_quote, snapshot
from server.quote_probe import probe_quote
from tests.cutover.test_quote_control_restore import setup
from tests.cutover.test_managed_quote_session import data, integer, double

VALUES = dict(account='synthetic-A', password='synthetic-A-only',
              cookie='sid=synthetic-A', sid='synthetic-A', device_id='synthetic-device')


class Wire:
    def __init__(self, frames=()):
        self.frames=list(frames); self.sent=[]; self.closed=False; self.drained=asyncio.Event()
    async def __aenter__(self): return self
    async def __aexit__(self, *args): self.closed=True
    async def send(self, blob): self.sent.append(blob)
    async def recv(self):
        if self.frames: return self.frames.pop(0)
        self.drained.set()
        await asyncio.Event().wait()


@pytest.fixture
def isolated_session(monkeypatch):
    from collector import market_snapshot
    closed=[]
    class Store:
        def __init__(self, *_): self._lock=threading.RLock(); self.conn=None
        def save(self, *_): return 0
    monkeypatch.setattr(managed, 'Store', Store)
    monkeypatch.setattr('pymysql.connect', lambda **kw: SimpleNamespace(close=lambda:closed.append(True)))
    monkeypatch.setattr(market_snapshot, 'fetch_snapshot', lambda *a: [])
    async def run(token, frame=None):
        updates=[]; opened=[]; wire=Wire([] if frame is None else [frame])
        monkeypatch.setattr(managed, 'authenticate', lambda *_: token)
        def connect(*args): opened.append(True); return wire
        monkeypatch.setattr(managed, 'market_connect', connect)
        task=asyncio.create_task(managed.collect(VALUES, lambda **kw:updates.append(kw), {}))
        drained=asyncio.create_task(wire.drained.wait())
        error=None
        try:
            done, _=await asyncio.wait({task,drained},timeout=2,return_when=asyncio.FIRST_COMPLETED)
            assert done, 'Synthetic collector did not process its supplied frame or terminate'
            if not task.done(): task.cancel()
            try: await task
            except asyncio.CancelledError: pass
            except Exception as exc: error=exc
        finally:
            if not task.done(): task.cancel()
            drained.cancel()
            await asyncio.gather(task,drained,return_exceptions=True)
        return SimpleNamespace(updates=updates, opened=opened, wire=wire, error=error)
    return run


async def probe(token, frame=None):
    wire=Wire([] if frame is None else [frame]); opened=[]
    def connect(*args): opened.append(True); return wire
    result=await probe_quote(creds=lambda:(VALUES['cookie'], VALUES['device_id'], VALUES['sid']),
        authenticate=lambda *_:token, connect=connect, ws_url=qb_ws.ws_url,
        ws_base='wss://synthetic.invalid', timeout_s=.02)
    return result, wire, opened


@pytest.mark.parametrize('token', [
    {'t':'synthetic-token','ea':1},
    {'t':'synthetic-token','ea':'1'},
    {'t':12345,'ea':9999999999999},
    {'t':'synthetic-token','ea':float('nan')},
    {'t':'synthetic-token','ea':float('inf')},
    {'t':'synthetic-token','ea':'invalid'},
    {'t':'synthetic-token','ea':True},
])
def test_probe_and_collect_reject_invalid_tokens_before_opening_websocket(token, isolated_session):
    async def run():
        tested, _, opened=await probe(token)
        live=await isolated_session(token)
        assert tested['ok'] is False
        assert opened == [] and live.opened == []
        assert isinstance(live.error, QuoteAuthenticationError)
        assert tested.get('code') == str(live.error), 'Both entry points must expose the same sanitized token stage'
    asyncio.run(run())


def test_short_ttl_is_rejected_by_test_and_start_consistently(isolated_session):
    async def run():
        token={'t':'synthetic-token','ea':int((time.time()+30)*1000)}
        tested, _, opened=await probe(token)
        live=await isolated_session(token)
        assert tested['ok'] is False and opened == [] and live.opened == []
        assert tested.get('code') == str(live.error) == 'QUOTE_TOKEN_EXPIRED'
    asyncio.run(run())


@pytest.mark.parametrize('as_string', [False, True])
def test_valid_token_and_subscription_ack_are_not_claimed_as_received_quotes(isolated_session, as_string):
    async def run():
        expiry=int((time.time()+600)*1000)
        token={'t':'synthetic-token','ea':str(expiry) if as_string else expiry}
        ack=qb_ws.encode_packet(5,ack_id=1)
        tested, wire, opened=await probe(token, ack)
        live=await isolated_session(token, ack)
        assert tested['ok'] is True and opened and live.opened
        assert wire.sent, 'Probe must actually request a subscription before accepting its ACK'
        assert not any(update.get('state')=='streaming' for update in live.updates)
        assert any(update.get('state')=='subscribed' for update in live.updates)
        assert not any(update.get('quotes_received', 0)>0 for update in live.updates)
    asyncio.run(run())


@pytest.mark.parametrize('packet_type', [3, 6])
def test_protocol_rejection_is_never_a_successful_probe_or_stream(packet_type, isolated_session):
    async def run():
        token={'t':'synthetic-token','ea':int((time.time()+600)*1000)}
        frame=qb_ws.encode_packet(packet_type,data=b'synthetic-sensitive-session',ack_id=1)
        tested, _, _=await probe(token, frame)
        live=await isolated_session(token, frame)
        assert tested['ok'] is False
        assert live.error is not None, 'A protocol rejection must terminate this session'
        assert not any(update.get('state')=='streaming' for update in live.updates)
        assert 'synthetic-sensitive-session' not in str(tested)
    asyncio.run(run())


def test_real_quote_payload_can_confirm_feed_without_a_separate_ack(isolated_session):
    payload=(data(2,b'2_100')+integer(4,100)+integer(5,2)+integer(59,1)
             +integer(16,3)+double(14,2.5)+double(23,500)+integer(56,int(time.time()*1000)))
    packet=qb_ws.encode_packet(qb_ws.PT_EVENT,qb_ws.EV_GROUP_MESSAGE_NOTIFICATION,
                              data(3,b'1_2')+integer(4,1)+data(5,payload))
    async def run():
        token={'t':'synthetic-token'}
        tested,_,_=await probe(token,packet)
        live=await isolated_session(token,packet)
        assert tested['ok'] is True and tested['data_received'] is True
        assert any(update.get('state')=='streaming' and update.get('quotes_received')==1 for update in live.updates)
        assert live.wire.closed
    asyncio.run(run())


@pytest.fixture
def immediate_backoff(monkeypatch):
    import server.quote_control as control_module
    now=[1000.0]
    original=asyncio.sleep
    async def advance(delay, **kwargs):
        now[0]+=delay
        await original(0)
    monkeypatch.setattr(asyncio, 'sleep', advance)
    monkeypatch.setattr(control_module,'time',SimpleNamespace(monotonic=lambda:now[0],time=time.time))
    return now


def explicit_auth_rejection():
    request=httpx.Request('GET','https://synthetic.invalid/token')
    return httpx.HTTPStatusError('synthetic rejected cookie',request=request,
        response=httpx.Response(401,request=request))


def test_stable_five_minute_streams_reset_consecutive_relogin_budget(tmp_path, immediate_backoff):
    save_quote(VALUES,tmp_path)
    async def run():
        reached=asyncio.Event(); logins=[]; streams=[]
        def login(*args):
            logins.append(True)
            return {'cookie':'sid=synthetic-renew-'+str(len(logins)), 'sid':'synthetic-renew-'+str(len(logins))}
        async def session(values, update):
            streams.append(True)
            for count in range(1,7):
                immediate_backoff[0]+=60
                update(state='streaming',quotes_received=count,quotes_written=count)
            if len(streams)==6:
                reached.set(); await asyncio.Event().wait()
            raise explicit_auth_rejection()
        control=QuoteControl(directory=tmp_path,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        await control.start('manager',persist=False)
        try:
            await asyncio.wait_for(reached.wait(), 2)
            assert len(logins)==5
            assert control.status('manager')['collector_state']=='streaming'
        finally: await control.stop('manager',persist=False)
    asyncio.run(run())


def test_transient_relogin_timeout_recovers_without_misreporting_password_failure(tmp_path, immediate_backoff):
    save_quote(VALUES,tmp_path)
    async def run():
        reached=asyncio.Event(); logins=[]
        def login(*args):
            logins.append(True)
            if len(logins)==1: raise httpx.ConnectTimeout('synthetic secret must stay hidden')
            return {'cookie':'sid=synthetic-fresh','sid':'synthetic-fresh'}
        async def session(values, update):
            if values['sid']!='synthetic-fresh': raise explicit_auth_rejection()
            update(state='streaming'); reached.set(); await asyncio.Event().wait()
        control=QuoteControl(directory=tmp_path,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        await control.start('manager',persist=False)
        try:
            await asyncio.wait_for(reached.wait(),2)
            assert len(logins)==2
            status=control.status('manager')
            assert status['collector_state']=='streaming'
            assert 'synthetic secret' not in str(status)
        finally: await control.stop('manager',persist=False)
    asyncio.run(run())


def test_repeated_real_authentication_rejection_has_finite_budget(tmp_path, immediate_backoff):
    save_quote(VALUES,tmp_path)
    async def run():
        logins=[]
        def login(*args):
            logins.append(True)
            return {'cookie':'sid=synthetic-rejected','sid':'synthetic-rejected'}
        async def session(*args): raise explicit_auth_rejection()
        control=QuoteControl(directory=tmp_path,reader=object(),login=login,session=session,db_check=lambda:{'ok':True})
        await asyncio.wait_for(control._supervise(snapshot(tmp_path)),2)
        assert 1 <= len(logins) <= 3
        assert control.status('manager')['collector_state']=='auth_failed'
    asyncio.run(run())


def test_persistent_relogin_network_failure_exhausts_budget_as_network_not_auth(tmp_path, immediate_backoff):
    # A network-only relogin failure moves to the slow retry cadence instead of stopping the feed.
    save_quote(VALUES,tmp_path)
    calls=[]
    def login(*args): calls.append(True); raise httpx.ReadTimeout('synthetic credential-shaped diagnostic')
    async def session(*args): raise explicit_auth_rejection()
    control=QuoteControl(directory=tmp_path,reader=object(),login=login,session=session)
    seen=[]
    async def run():
        task=asyncio.create_task(control._supervise(snapshot(tmp_path)))
        try:
            deadline=time.monotonic()+4
            while len(calls)<5 and time.monotonic()<deadline:
                status=control.status('manager');seen.append((status['collector_state'],status['code'],status['note']))
                await asyncio.sleep(0)
            assert not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
    asyncio.run(asyncio.wait_for(run(),5))
    assert len(calls)>=5
    assert not {state for state,_,_ in seen}&{'error','auth_failed'}
    assert any(state=='retrying' and code=='QUOTE_LOGIN_NETWORK_FAILED' and '每5分钟' in note for state,code,note in seen)
    status=control.status('manager')
    assert 'synthetic credential-shaped' not in str(status)
    assert snapshot(tmp_path)['password']==VALUES['password']


def test_same_login_cookie_device_is_used_instead_of_invented_or_stale_device(tmp_path):
    save_quote(VALUES,tmp_path)
    control=QuoteControl(directory=tmp_path,login=lambda *_:{
        'cookie':'sid=synthetic-new; device_id=server-selected-device','sid':'synthetic-new'})
    result=asyncio.run(control.save('manager',{'account':VALUES['account'],'password':'synthetic-new-pass',
        'expected_revision':control.status('manager').get('revision')}))
    assert result['device_id_set'] is True
    assert snapshot(tmp_path)['device_id']=='server-selected-device'
    assert 'server-selected-device' not in str(result)


@pytest.mark.parametrize('operation', ['test','save'])
def test_account_switch_without_password_never_reuses_other_account_secrets(tmp_path, operation):
    save_quote(VALUES,tmp_path); seen=[]
    async def check(values): seen.append(values); return {'ok':True}
    control=QuoteControl(directory=tmp_path,reader=object(),probe=check,db_check=lambda:{'ok':True})
    async def run():
        with pytest.raises(ValueError):
            await getattr(control,operation)('manager',{'account':'synthetic-B','password':'',
                'expected_revision':control.status('manager').get('revision')})
    asyncio.run(run())
    assert snapshot(tmp_path)['account']==VALUES['account']
    assert seen==[], 'Identity rejection must happen before probing any credentials'


def test_shared_revision_rejects_stale_same_account_save_and_test(tmp_path):
    save_quote(VALUES,tmp_path)
    first=QuoteControl(directory=tmp_path,login=lambda *_:{'cookie':'sid=synthetic-new','sid':'synthetic-new'})
    second=QuoteControl(directory=tmp_path)
    stale=first.status('A').get('revision')
    assert stale is not None, 'Shared public configuration must expose a revision'
    async def run():
        await first.save('A',{'account':VALUES['account'],'password':'synthetic-new','expected_revision':stale})
        for operation in ('save','test'):
            with pytest.raises(ValueError):
                await getattr(second,operation)('B',{'account':VALUES['account'],'password':'','expected_revision':stale})
    asyncio.run(run())
    assert snapshot(tmp_path)['password']=='synthetic-new'


@pytest.mark.parametrize('dependency', ['database','reader','dictionary'])
def test_probe_cannot_pass_when_start_dependency_is_unavailable(tmp_path, monkeypatch, dependency):
    save_quote(VALUES,tmp_path)
    async def connected(values): return {'ok':True,'wss_open':True,'note':'synthetic connected'}
    if dependency=='dictionary': monkeypatch.setenv('QB_DICTIONARY_SOURCE','synthetic-invalid')
    control=QuoteControl(directory=tmp_path,reader=None if dependency=='reader' else object(),
        probe=connected,db_check=lambda:{'ok':dependency!='database','note':'synthetic missing schema'})
    tested=asyncio.run(control.test('manager',{'expected_revision':control.status('manager').get('revision')}))
    assert tested['ok'] is False
    assert tested.get('code'), 'Return the sanitized failing stage rather than a green connection result'


@pytest.mark.parametrize('frame', [None, qb_ws.encode_packet(5,ack_id=999)])
def test_handshake_or_unrelated_ack_is_not_subscription_success(frame):
    tested, _, _=asyncio.run(probe({'t':'synthetic-token'},frame))
    assert tested['ok'] is False
    assert tested['wss_open'] is True
    assert tested.get('code'), 'Expose the reached stage without inventing subscription or data success'


def test_two_controllers_with_one_revision_cannot_overwrite_each_other(tmp_path):
    save_quote(VALUES,tmp_path)
    def login(account,password): return {'cookie':'sid='+account,'sid':account}
    first=QuoteControl(directory=tmp_path,login=login)
    second=QuoteControl(directory=tmp_path,login=login)
    revision=first.status('A').get('revision')
    assert revision is not None
    async def run():
        results=await asyncio.gather(*[
            control.save('manager',{'account':account,'password':account+'-only','expected_revision':revision})
            for control,account in ((first,'synthetic-B'),(second,'synthetic-C'))],return_exceptions=True)
        assert sum(isinstance(result,ValueError) for result in results)==1
        assert sum(isinstance(result,dict) for result in results)==1
    asyncio.run(run())
    saved=snapshot(tmp_path)
    assert saved['account'] in ('synthetic-B','synthetic-C')
    assert (saved['password'],saved['cookie'],saved['sid']) == (
        saved['account']+'-only','sid='+saved['account'],saved['account'])


@pytest.mark.parametrize('operation', ['save','test','start'])
@pytest.mark.parametrize('revision_kind', ['missing','stale'])
def test_http_mutation_requires_current_shared_revision(setup, operation, revision_kind):
    client, control, headers, seen=setup
    save_quote(VALUES,control.directory)
    body={'account':VALUES['account'],'password':''} if operation!='start' else {}
    if revision_kind=='stale': body['expected_revision']='synthetic-stale-revision'
    path='/api/im/quote'+('' if operation=='save' else '/'+operation)
    response=client.request('PUT' if operation=='save' else 'POST',path,json=body,headers=headers['manager'])
    assert response.status_code==400
    assert 'QUOTE_CONFIG_CHANGED_RELOAD' in response.text
    assert snapshot(control.directory)==VALUES
    assert seen['probe']==seen['session']==0


def test_other_controller_cannot_modify_or_probe_credentials_of_running_collector(tmp_path):
    save_quote(VALUES,tmp_path)
    async def run():
        async def session(values,update): await asyncio.Event().wait()
        first=QuoteControl(directory=tmp_path,reader=object(),session=session,db_check=lambda:{'ok':True})
        second=QuoteControl(directory=tmp_path,reader=object(),db_check=lambda:{'ok':True})
        await first.start('A',{'expected_revision':first.status('A')['revision']})
        try:
            for operation in ('save','test'):
                with pytest.raises(ValueError):
                    await getattr(second,operation)('B',{'account':VALUES['account'],'password':'',
                        'expected_revision':second.status('B')['revision']})
            assert first.status('A')['collector_active'] is True
            assert snapshot(tmp_path)==VALUES
        finally: await first.stop('A',persist=False)
    asyncio.run(run())
