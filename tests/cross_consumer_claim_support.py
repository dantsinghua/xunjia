"""Independent service contract: separate business databases share one physical Qidian account."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import json
from threading import Barrier, RLock
import pytest
from fastapi.testclient import TestClient
from relay.gateway_paths import account_paths
from tests import institution_test_support as support

WB = 'synthetic-workbench'
QD11, QD22 = '700000011', '700000022'
OWNER = support.OWNER
_actor = ContextVar('claim_test_consumer', default='collector')


class ObservedGateway(support.Paths):
    def __init__(self):
        super().__init__()
        self.lock = RLock()
        self.operations = []

    def open(self, request, *args, **kwargs):
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(request.full_url)
        route = parse_qs(url.query)['path'][0]
        operation = url.path.rsplit('/', 1)[-1]
        with self.lock:
            self.operations.append((_actor.get(), route, operation))
            return super().open(request, *args, **kwargs)

    def business_reads(self, actor, uid):
        physical = account_paths(WB, uid)['uplink_path']
        return [op for name, path, op in self.operations if name == actor and path == physical and op in ('pending', 'download')]


class Portal:
    def __init__(self, path, monkeypatch):
        self.name = path.name
        self.site = support.build_harness(path, monkeypatch, selected=False)

    @property
    def repo(self):
        return self.site['repository']

    def perform(self, func, *args, **kwargs):
        active = _actor.set(self.name)
        try:
            return func(*args, **kwargs)
        finally:
            _actor.reset(active)

    def catalog(self):
        response = self.perform(self.site['api'].get, '/api/im/catalog')
        assert response.status_code == 200
        data = response.json()['data']
        return {row['account_uid']: row for wb in data['workbenches'] if wb['workbench_id'] == WB for row in wb['accounts']}

    def select(self, uid, owner=OWNER):
        current = self.repo.binding_for(owner)
        return self.perform(self.site['api'].post, '/api/im/binding/select', json={
            'workbench_id': WB, 'account_uid': uid, 'expected_version': current['version'] if current else 0,
        })

    def tick(self):
        self.perform(self.site['app'].state.institution.tick)
        self.perform(self.site['app'].state.inbox.poll_once)

    def ready(self, uid, owner=OWNER):
        binding = self.repo.binding_for(owner)
        adapter = self.site['app'].state.institution.current_adapter(owner)
        return bool(binding and binding['account_uid'] == uid and adapter and adapter.context_ready)

    def restart(self):
        old = self.site
        old['stack'].close()
        old['repository'].db.close()
        app = self.perform(old['make_app'])
        client = old['stack'].enter_context(TestClient(app))
        client.headers['Authorization'] = 'Bearer ' + old['bearer']
        old.update(app=app, api=client, client=client, repository=app.state.repository, runtime=app.state.institution)

    def close(self):
        self.site['stack'].close()
        self.repo.db.close()


def insert_unknown_with_similar_inbound(site, uid):
    """Synthetic unresolved send and unrelated inbound share text, but neither has native evidence."""
    with site.repo.write(OWNER) as tx:
        tx.execute('INSERT INTO xj2_thread(thread_id,owner_id,workbench_id,account_uid,peer_uid,ingest_revision,analyzed_revision) '
                   'VALUES(?,?,?,?,?,?,?)', ('t-old', OWNER, WB, uid, 'fake-peer', 1, 0))
        tx.execute('INSERT INTO xj2_command(command_id,request_id,member_id,group_id,thread_id,state,content_hash,body_json,basis_json,'
                   'result_json,cancel_requested,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('unknown-old', 'request-old', 'm-old', 'g-old', 't-old', 'UNKNOWN', 'synthetic-hash',
                    json.dumps({'text': 'synthetic-duplicate'}), '{}', '{}', 0, 100, 200))
        tx.execute('INSERT INTO xj2_message(message_id,thread_id,event_id,content_hash,source_seq,ingest_revision,direction,kind,text,'
                   'occurred_at,received_at,trade_day,historical) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   ('event-old','t-old','evt','unrelated-hash',1,1,'in','text','synthetic-duplicate',101,102,'2026-12-01',1))


def prior_evidence(site):
    with site.repo.db.transaction(write=False) as tx:
        return (dict(tx.execute("SELECT * FROM xj2_command WHERE command_id='unknown-old'").fetchone()),
                dict(tx.execute("SELECT * FROM xj2_message WHERE message_id='event-old'").fetchone()))


def competing_selects(first, second):
    ready = Barrier(2)
    def claim(site):
        ready.wait(timeout=10)
        return site.select(QD11)
    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(claim, (first, second)))

class PhysicalWorkbench:
    """Model the documented collector wire independently of the service's claim implementation."""
    def __init__(self, root, wire, first):
        import uuid
        from relay.gateway_paths import CONTRACT
        from server.receiver_ledger import ReceiverLedger
        self.wire, self.keys, self.root = wire, first.site['keys'], root
        self.clock = lambda: first.site['clock'][0]
        self.uuid, self.contract = uuid.uuid4, CONTRACT
        self.claim_file=root/'reference-holders.json'
        self.claims={key:tuple(row) for key,row in json.loads(self.claim_file.read_text()).items()} if self.claim_file.exists() else {}
        self.receivers, self.channels, self.bridges = {}, {}, {}
        self.requests, self.results, self.business, self.native_calls = [], [], [], []
        self.revision = 0
        self.adopted = set()
        self.legacy_no_claim = False
        for uid in (QD11,QD22):
            channel = support.collector(first.site, WB, uid, filename='wire-'+uid+'.db')
            self.channels[uid] = channel
            self.receivers[uid] = ReceiverLedger(root/(uid+'-native.db'),channel.binding,clock=self.clock)
            channel.manifest_handler = lambda data, key=uid: self.handle(key, data)
            from relay.collector_bridge import CollectorBridge
            original_poll=channel.poll
            def recorded_poll(*args, key=uid, original=original_poll, **kwargs):
                rows=original(*args,**kwargs)
                self.business.extend((key,r['envelope']['kind'],r['envelope']['payload'].get('command_id')) for r in rows)
                return rows
            channel.poll=recorded_poll
            def synthetic_native(command):
                self.native_calls.append(command['command_id'])
                return {'status':'failed','evidence':'synthetic-native-invocation'}
            bridge=CollectorBridge(ledger=self.receivers[uid],adapters={'oss':channel},native_send=synthetic_native,
                                   native_reconcile=lambda _:None)
            bridge.readiness_guard=lambda:True
            self.bridges[uid]=bridge


    def reboot(self,portal):
        return type(self)(self.root,self.wire,portal)

    def approve_adoption(self,uid,consumer,holder,service_context,service_version):
        self.adopted.add((uid,consumer,holder))

    def holder(self, uid):
        return self.claims[uid][:2]

    def physical(self, uid):
        ledger=self.receivers[uid]
        with ledger._db() as db:
            row=db.execute('SELECT context_id,version FROM rx_context WHERE scope=?',(ledger.scope,)).fetchone()
        return tuple(row) if row else None

    def advert(self, uid):
        import hashlib
        pair=self.claims.get(uid)
        if pair:
            return {'state':'occupied','generation':1,'consumer_id':pair[0],'holder_id':pair[1]}
        existing=self.physical(uid)
        if existing:
            return {'state':'legacy','generation':0,'context_sha256':hashlib.sha256(existing[0].encode()).hexdigest()}
        return {'state':'free','generation':0}

    def publish(self, uid, op, route, payload):
        from relay.protocol import Codec, envelope
        self.revision+=1;now=self.clock()
        binding=self.keys.binding(WB,uid)
        data=envelope(binding,'manifest',{**payload,'op':op,'contract':self.contract,'revision':self.revision,'updated_at':now},
                      message_id='test-'+self.uuid().hex,created_at=now,expires_at=now+3600)
        self.wire.client(route).upload('physical.bin',Codec(binding,clock=self.clock).pack(data))

    def rows(self):
        rows=[dict(account_id=slot,account_uid=uid,channel='qidian',online=True,paths=account_paths(WB,uid),
                   capabilities=['negotiation-v22-watermark','negotiation-v22-fresh-context'])
              for uid,slot in ((QD11,'qd11'),(QD22,'qd22'))]
        if not self.legacy_no_claim:
            for row in rows:
                row['claim']=self.advert(row['account_uid'])
                row['capabilities'].append('negotiation-v22-account-claim')
        return rows

    def heartbeat(self, site):
        from relay.gateway_paths import DIRECTORY_PATH
        self.publish('directory','directory',DIRECTORY_PATH,{'workbench_name':'synthetic','accounts':self.rows()})
        site.tick()

    def result_route(self, uid, consumer):
        # Use the documented path, independently of the service implementation.
        import base64,hashlib
        from relay.protocol import canonical
        raw=canonical(['qtrade-account-claim-result-v1',self.keys.institution_id,WB,'qidian',uid,consumer])
        return 'xc'+base64.b32encode(hashlib.sha256(raw).digest()).decode('ascii')[:18].lower()

    def reply(self, uid, payload):
        route=self.result_route(uid,payload['consumer_id'])
        self.results.append((uid,route,dict(payload)))
        self.publish(uid,'account_claim_result',route,payload)

    def handle(self, uid, data):
        p=data['payload'];op=p.get('op')
        if op in ('sync_contacts','data_ack'):return
        if op=='sync_account_claims':
            route=self.result_route(uid,p['consumer_id'])
            self.publish(uid,'account_claim_directory',route,{'consumer_id':p['consumer_id'],'holder_id':p['holder_id'],
                'request_id':p['request_id'],'workbench_name':'synthetic','accounts':self.rows()})
            return
        if op!='claim_account':return
        self.requests.append((uid,dict(p)))
        result={k:p[k] for k in ('consumer_id','holder_id','request_id')}
        pair=(p['consumer_id'],p['holder_id'])
        old=self.claims.get(uid)
        ctx=self.physical(uid)
        # A legacy owner needs the exact old context or a reviewed handover for the mismatched physical context.
        if old and (pair!=old[:2] or p['expected_generation']!=1):
            result.update(status='conflict',generation=1,reason='ACCOUNT_CLAIM_CHANGED')
        elif not old and (p['expected_generation']!=0 or ctx and p['context_id']!=ctx[0] and (uid,*pair) not in self.adopted):
            result.update(status='conflict',generation=0,reason='ACCOUNT_LEGACY_OWNER_UNCONFIRMED')
        else:
            version=max(p['context_version'],(ctx[1]+int(ctx[0]!=p['context_id'])) if ctx else 1)
            self.claims[uid]=(*pair,p['context_id'],version)
            self.claim_file.write_text(json.dumps(self.claims))
            state=self.receivers[uid].activate_context(p['context_id'],version)
            result.update(status='granted',generation=1,context_id=p['context_id'],context_version=version,renewal_challenge=p['renewal_challenge'])
            self.reply(uid,result)
            self.channels[uid].publish_manifest({'contract':self.contract,'op':'context_ready',**state,'renewal_challenge':p['renewal_challenge']})
            return
        self.reply(uid,result)

    def drain(self):
        for bridge in self.bridges.values():
            bridge.run_once()

    def settle(self,sites,rounds=3):
        for _ in range(rounds):
            now = max(site.site['clock'][0] for site in sites) + 3
            self.wire.now = now
            for site in sites:site.site['clock'][0] = now
            self.drain()
            for site in sites:self.heartbeat(site)


@pytest.fixture
def claim_bench(tmp_path,monkeypatch):
    wire=ObservedGateway();monkeypatch.setattr(support,'Paths',lambda:wire)
    a,b=[Portal(tmp_path/name,monkeypatch) for name in ('alpha','bravo')]
    try:
        bench=PhysicalWorkbench(tmp_path,wire,a)
        for site in (a,b):bench.heartbeat(site)
        assert a.repo.db.path!=b.repo.db.path
        yield a,b,bench
    finally:
        a.close();b.close()

def send_probe(site, uid, label, *, adapter=None):
    """Use the real command path with a validated synthetic command and a counting native sink."""
    import hashlib
    from relay.protocol import validate_command
    rt=site.site['app'].state.institution
    adapter=adapter or rt.current_adapter(OWNER)
    if adapter is None:return None
    text='synthetic native transition'
    cmd=dict(kind='send_text',op='send_text',command_id=label,owner_user_id=OWNER,account_uid=uid,
             workbench_id=WB,peer_id='700001234',text=text,content_hash=hashlib.sha256(text.encode()).hexdigest(),
             business_version='2.2',transport='oss',context_id=adapter.context_id,control_version=1,account_epoch=0,
             source_watermark=0,receiver_fence_id='',receiver_fence_version=0,expires_at=site.site['clock'][0]+300)
    validate_command(cmd,adapter.binding)
    try:return site.perform(adapter.send,cmd)
    except Exception as exc:
        from server.file_gateway_transport import CollectorNotReady
        if not isinstance(exc,CollectorNotReady):raise
        return None


def seed_existing_binding(site,uid,old_context,version,*,renewal=True):
    from relay.gateway_paths import CONTRACT
    rt=site.site['app'].state.institution
    site.repo.bind_account(OWNER,uid,WB)
    site.repo.save_preferences(OWNER,{'context_id':old_context,'context_version':version,'context_started_at':10,
        'context_ready':True,'relay_wire_epoch':'e'*32,'relay_key_confirmation_pending':renewal,
        'relay_contract':CONTRACT,'relay_institution_id':rt.keys.institution_id,'collector_account_id':'qd11',
        **rt._credential_tags(rt.config,rt.keys)})
    rt.restore()
