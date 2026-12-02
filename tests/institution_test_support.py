"""Offline institution harness: real runtime/protocol/HTTP, synthetic vendor HTTP only."""
from tests.tls_material import ready_collector
from collections import defaultdict
from contextlib import ExitStack
import json
from pathlib import Path
import time
import urllib.request
from urllib.parse import urlsplit, parse_qs
from email import policy
from email.parser import BytesParser
import uuid

import pytest
from fastapi.testclient import TestClient

from tests.tls_material import tls_config
from relay.file_gateway import FileGatewayClient
from relay.gateway_paths import CONTRACT, DIRECTORY_PATH, ORGANIZATION_PATH, InstitutionKeys, account_paths
from relay.protocol import Codec, envelope
from server.app import create_app
from server.auth import AuthConfig, AuthUser
from server.institution_transport import InstitutionTransport
from server.quote_control import QuoteControl
from tests.cutover.file_gateway_fakes import AUTH, Response, decode_token


class Paths:
    """Vendor HTTP seam; queue identity includes the explicit built-in path."""
    def __init__(self):
        self.queues = defaultdict(list)
        self.calls = []
        self.now = time.time()
        self.lose_download = False
        self.accepted_auth=[AUTH]
        self.on_upload = None

    def client(self, path):
        return FileGatewayClient(BASE, AUTH, path=path, opener=self, clock=lambda: self.now)

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        path = parse_qs(url.query)['path'][0]
        operation = url.path.rsplit('/', 1)[-1]
        headers = {k.lower(): v for k, v in request.header_items()}
        authorized=False
        for candidate in self.accepted_auth:
            try:authorized=decode_token(headers['accesstoken'],candidate)['key']==candidate.key
            except (ValueError,KeyError):continue
            if authorized:break
        if not authorized:return Response(401,b'{}')
        self.calls.append((path, operation))
        queue = self.queues[path]
        if operation == 'pending':
            return Response(200, json.dumps({'pending': len(queue)}).encode())
        if operation == 'upload':
            message = BytesParser(policy=policy.default).parsebytes(
                ('Content-Type: ' + headers['content-type'] + '\r\n\r\n').encode() + request.data)
            part = next(message.iter_parts())
            assert part.get_param('name', header='content-disposition') == 'file'
            name = part.get_filename()
            queue.append((name, part.get_payload(decode=True)))
            if self.on_upload is not None:self.on_upload(path)
            return Response(200, json.dumps({'file_key': str(uuid.uuid4()), 'file_name': name}).encode())
        assert operation == 'download'
        if not queue:
            return Response(204)
        name, raw = queue.pop(0)
        if self.lose_download:
            raise TimeoutError('synthetic consumed file')
        return Response(200, raw, {'Content-Type': 'application/octet-stream',
                                   'Content-Disposition': 'attachment; filename="' + name + '"'})

OWNER = 'qa-directory-owner'
BASE = 'https://relay.invalid'
YAML = 'auth:\n  key: ' + AUTH.key + '\n  sm4_key: ' + AUTH.sm4_key.decode() + '\n'


def build_harness(tmp_path, monkeypatch, *, configured=True, selected=True):
    root = Path(tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    clock = [time.time()]
    wire = Paths()
    wire.now = clock[0]
    config = root / 'institution.json'
    auth_file = root / 'institution-auth.yaml'
    if configured:
        auth_file.write_text(YAML)
        auth_file.chmod(0o600)
        config.write_text(json.dumps({'contract': CONTRACT, 'base_url': BASE,
                                     'auth_file': auth_file.name, **tls_config()}))
        config.chmod(0o600)
    for name in ('XUNJIA_TRANSPORT_CONFIG', 'XUNJIA_MQ_CONNECTION_CONFIG',
                 'XUNJIA_WEB_DIST', 'XUNJIA_QUOTE_SOURCE', 'XUNJIA_REFERENCE_CONFIG',
                 'XUNJIA_DIFY_URL', 'XUNJIA_AGGREGATION_PROFILE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('XUNJIA_STATE_DIR', str(root / 'state'))
    monkeypatch.setenv('XUNJIA_INSTITUTION_CONFIG', str(config))
    monkeypatch.setenv('XUNJIA_MQ_ALLOW_HTTP', '0')
    # Shared connection writes are maintainer-only; the fixture owner maintains them.
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS', OWNER)

    def only_synthetic(opener, request, *args, **kwargs):
        url = urlsplit(request.full_url)
        assert url.hostname and url.hostname.endswith('.invalid'), 'Only synthetic vendor HTTP allowed'
        assert url.path.endswith(('/api/files/pending', '/api/files/upload', '/api/files/download'))
        return wire.open(request, kwargs.get('timeout', 15))
    monkeypatch.setattr(urllib.request.OpenerDirector, 'open', only_synthetic)

    database = 'sqlite:///' + str(root / 'business.db')
    def make_app():
        monkeypatch.setenv('XUNJIA_STATE_DIR', str(root / 'state'))
        monkeypatch.setenv('XUNJIA_INSTITUTION_CONFIG', str(config))
        # Business contract fixtures inject admission only; real worker/queue
        # rejection and signed context activation are tested separately.
        app = create_app(database_url=database, enable_background=False, submission_guard=lambda _owner: None,
                         quote_control=QuoteControl(directory=root / 'quote'),
                         auth_config=AuthConfig(sso_secret='synthetic-institution-sso',
                                                session_secret='s' * 40, clock=lambda: clock[0], state_dir=str(tmp_path / "state")))
        if app.state.institution.configured:
            app.state.institution.restore()
        return app

    app = make_app()
    stack = ExitStack()
    api = stack.enter_context(TestClient(app))
    bearer = app.state.auth.issue_token(AuthUser(OWNER, OWNER))
    api.headers['Authorization'] = 'Bearer ' + bearer
    keys = InstitutionKeys.from_auth(AUTH)
    s = {'app': app, 'api': api, 'repository': app.state.repository,
         'runtime': app.state.institution, 'wire': wire, 'vendor': wire,
         'tmp': root, 'now': clock[0], 'clock': clock, 'keys': keys, 'auth': AUTH,
         'base': BASE, 'connection': config, 'profiles': config, 'auth_file': auth_file,
         'make_app': make_app, 'bearer': bearer, 'token': bearer,
         'client': api, 'stack': stack, 'monkeypatch': monkeypatch}
    revisions = defaultdict(int)
    accounts = defaultdict(dict)

    def upload(wb, uid, kind, payload, path, stamp):
        binding = keys.binding(wb, uid)
        data = envelope(binding, kind, payload,
                        message_id='fixture-' + kind + '-' + wb + '-' + uid + '-' + str(payload['revision']),
                        created_at=stamp, expires_at=stamp + 86400)
        wire.client(path).upload(wb + '-' + uid + '-' + kind + '.bin',
                                 Codec(binding, clock=lambda: clock[0]).pack(data))
        return data

    from tests.institution_claim_peer import CAPABILITY, FixtureAccountClaims
    def advance_claim_event():
        # Distinct native state transitions must not become contradictory equal-time snapshots.
        clock[0]+=0.0001
        wire.now=clock[0]
    claims=FixtureAccountClaims(keys,accounts,upload,lambda:clock[0],advance_claim_event)
    def advertise(wid, stamp=None):
        stamp=clock[0] if stamp is None else stamp
        revisions[('directory',wid)] += 1
        return upload(wid,'directory','manifest',{'contract':CONTRACT,'op':'directory',
            'revision':revisions[('directory',wid)],'updated_at':stamp,'workbench_name':'Collector '+wid,
            'accounts':list(accounts[wid].values())},DIRECTORY_PATH,stamp)
    s['fixture_claims'],s['advertise'],s['accounts']=claims,advertise,accounts

    def publish(wid, uid, kind, *, extra=None, expired=False, capabilities=True, online=True,
                updated_at=None, owner=None):
        extra = dict(extra or {})
        stamp = updated_at if updated_at is not None else clock[0] - (61 if expired else 0)
        if kind == 'catalog':
            accounts[wid][uid] = {'account_id': 'native-' + uid, 'account_uid': uid,
                'channel': 'qidian', 'online': online, 'paths': account_paths(wid, uid),
                'capabilities': extra.get('capabilities', ['negotiation-v22-watermark', 'negotiation-v22-session-reset', CAPABILITY] if capabilities else [])}
            if CAPABILITY in accounts[wid][uid]['capabilities']:
                accounts[wid][uid]['claim']=claims.advert(wid,uid)
            return advertise(wid,stamp)
        revisions[('friends', wid, uid)] += 1
        data = upload(wid, uid, 'contacts', {'contract': CONTRACT, 'op': 'friends',
            'revision': revisions[('friends', wid, uid)], 'updated_at': stamp,
            'contacts': extra.get('contacts', [{'uin': 'peer-' + wid + '-' + uid,
                                               'name': 'Person ' + wid}])}, account_paths(wid, uid)['friends_path'], stamp)
        if 'org_state' in extra:
            revisions['organization'] += 1
            upload(wid, 'organization', 'manifest', {'contract': CONTRACT, 'op': 'organization',
                'revision': revisions['organization'], 'updated_at': extra.get('org_updated_at') or stamp,
                'state': extra['org_state'], 'org': extra.get('org', {})}, ORGANIZATION_PATH, stamp)
        return data

    s['publish'] = publish
    s['seed'] = lambda wid, uid, **kw: (publish(wid, uid, 'catalog', **kw), publish(wid, uid, 'contacts', **kw))
    def refresh():
        runtime = s['app'].state.institution
        runtime.tick()
        for wb, rows in accounts.items():
            for uid in rows:
                runtime.directory.consume(runtime.client(account_paths(wb, uid)['friends_path']))
    s['refresh'] = refresh
    s['advance'] = lambda seconds: (clock.__setitem__(0, clock[0] + seconds), setattr(wire, 'now', clock[0]))
    if selected:
        for wb, uids in [('wb-a', ['account-a', 'account-b']), ('wb-b', ['account-c', 'account-d'])]:
            for uid in uids:
                s['seed'](wb, uid)
        refresh()
        response = api.post('/api/im/binding/select', json={
            'workbench_id': 'wb-a', 'account_uid': 'account-a', 'expected_version': 0})
        assert response.status_code == 200, response.text
        api.headers["X-Xunjia-Context"]=response.json()["data"]["binding"]["context_id"]
        # A selected fixture represents a fully connected current-protocol peer.
        # Use real signed manifests/receiver ledger; no business command is sent.
        finish_selection(s,'wb-a','account-a')
    return s


def finish_selection(s, wb, uid, *, owner=OWNER, previous=None):
    """Wait at the real collector boundary before testing an already connected business workspace."""
    rt=s['app'].state.institution
    cache=s.setdefault('fixture_collectors',{})
    pairs=[(wb,uid)] if previous is None else list(dict.fromkeys([previous,(wb,uid)]))
    for _ in range(12):
        for wid,account in pairs:
            key=(wid,account)
            if key not in cache:
                import hashlib
                name=hashlib.sha256(repr(key).encode()).hexdigest()[:20]
                cache[key]=collector(s,wid,account,filename='fixture-claim-'+name+'.db')
            queue=s['wire'].queues[account_paths(wid,account)['downlink_path']]
            # Other tests own their business commands. Never dequeue them to make setup pass.
            while queue:
                blob=queue[0][1]
                data=Codec(s['keys'].binding(wid,account),clock=lambda:s['clock'][0]).unpack(blob)
                if data['kind']!='manifest':break
                cache[key].poll(limit=1)
        rt.tick()
        s['app'].state.inbox.poll_once()
        bound=s['repository'].binding_for(owner)
        adapter=rt.current_adapter(owner)
        if bound and (bound['workbench_id'],bound['account_uid'])==(wb,uid) and adapter and adapter.context_ready:
            return
    raise AssertionError('synthetic collector did not confirm the selected account')


def select_and_wait(s, wb, uid, version, *, owner=OWNER):
    old=s['repository'].binding_for(owner)
    response=s['api'].post('/api/im/binding/select',json={'workbench_id':wb,'account_uid':uid,'expected_version':version})
    response.selection_before=old
    if response.is_success:
        finish_selection(s,wb,uid,owner=owner,previous=(old['workbench_id'],old['account_uid']) if old else None)
    return response


@pytest.fixture
def selection(tmp_path, monkeypatch):
    s = build_harness(tmp_path, monkeypatch)
    enable_control_peer(s)
    try:
        yield s
    finally:
        s['stack'].close()


def directory_request(s, *, refresh=False, wid=None, uid=None):
    if refresh:
        s['refresh']()
    if wid is not None:
        return json.dumps(s['app'].state.institution.directory.contacts(wid, uid, OWNER))
    return s['api'].get('/api/im/catalog').text


def collector(s, wid='wb-a', uid='account-a', *, filename='collector.db'):
    keys = s['keys']
    paths = account_paths(wid, uid)
    channel=ready_collector(InstitutionTransport(keys.binding(wid, uid),
        s['wire'].client(paths['downlink_path']), s['wire'].client(paths['uplink_path']),
        s['tmp'] / filename, role='collector', institution_owner=keys.owner_id,
        clock=lambda: s['clock'][0]))
    from server.receiver_ledger import ReceiverLedger
    ledger=ReceiverLedger(s['tmp']/(filename+'.context-receiver'),channel.binding,clock=lambda:s['clock'][0])
    def manifests(data):
        payload=data['payload']
        if s['fixture_claims'].handle(wid,uid,payload,ledger,channel,s['advertise']):return
        if payload.get('op')=='activate_context':
            state=ledger.activate_context(payload['context_id'],payload['context_version'],published_source_highwater=channel.store.source_highwater)
            channel.publish_manifest({'contract':CONTRACT,'op':'context_ready',**state,
                **({'renewal_challenge':payload['renewal_challenge']} if payload.get('renewal_challenge') else {})})
        elif payload.get('op')=='sync_contacts':return
        else:raise AssertionError('Unexpected synthetic collector manifest')
    channel.manifest_handler=manifests
    return channel


def enable_control_peer(s):
    """Run an explicit synthetic collector on control uploads, never a business sender.

    New cross-consumer/race fixtures remain manually driven. Old integration and
    browser fixtures opt in so they exercise signed xc replies and asynchronous
    claim/release rather than assuming shared directory files grant ownership.
    """
    from threading import RLock
    lock=RLock();running=set()
    controls={'sync_account_claims','claim_account','release_account','activate_context','sync_contacts','data_ack'}
    def uploaded(path):
        with lock:
            if path in running:return
            pair=next(((wb,uid) for wb,rows in list(s['accounts'].items()) for uid in list(rows)
                       if account_paths(wb,uid)['downlink_path']==path),None)
            if pair is None:return
            cache=s.setdefault('fixture_collectors',{})
            if pair not in cache:
                name='fixture-claim-'+hashlib.sha256(repr(pair).encode()).hexdigest()[:20]+'.db'
                cache[pair]=collector(s,*pair,filename=name)
            channel=cache[pair];running.add(path)
            try:
                queue=s['wire'].queues[path]
                while queue:
                    decoded=channel.codec.unpack(queue[0][1])
                    if decoded['kind']!='manifest' or decoded['payload'].get('op') not in controls:break
                    channel.poll(limit=1)
            finally:running.remove(path)
    import hashlib
    s['wire'].on_upload=uploaded
    return uploaded


def selection_readback(s, response, *, owner=OWNER):
    """Read the completed state separately from the accepted POST's pending response."""
    assert response.is_success, response.text
    bound=s['repository'].binding_for(owner)
    assert bound is not None
    selected=s['app'].state.collector_selection.catalog(owner)['selected']
    assert selected['claim_state']=='claimed'
    before=getattr(response,'selection_before',None)
    reset=bool(before and before['version']!=bound['version'])
    retained={}
    if reset:
        with s['repository'].db.transaction(write=False) as tx:
            audits=tx.execute("SELECT data_json FROM xj2_audit WHERE owner_id=? AND kind='workspace_reset' AND entity_id=? ORDER BY created_at",
                              (owner,bound['account_uid'])).fetchall()
        matches=[json.loads(row['data_json']) for row in audits
                 if json.loads(row['data_json']).get('workbench_id')==bound['workbench_id']]
        assert matches, 'Completed switch must retain its durable audit'
        retained=matches[-1]['retained_counts']
    return {'binding':bound,'selected':selected,'reset':reset,'retained_counts':retained,
            'contacts':s['app'].state.collector_selection.contacts(owner)}
