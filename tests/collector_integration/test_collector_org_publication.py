"""Integration with the complete pinned Windows collector source."""
import asyncio
from tests.collector_source_support import collector_module
import json
from types import SimpleNamespace
import pytest
from relay.gateway_paths import CONTRACT, ORGANIZATION_PATH, InstitutionKeys, account_paths
from relay.protocol import Codec, envelope
from tests.cutover.test_org_failure_reporting_contract import directory, good_org


@pytest.fixture
def producer(tmp_path, monkeypatch, directory):
    # Import only the current producer and its local host class; never AgentApp,
    # native adapters, credentials, ADB, network clients, or a real account store.
    module = collector_module("ossbox.institution")
    state = {'book': {'org_state': 'ready', 'org': good_org()}, 'raise': None,
             'uploaded': [], 'during_upload': None, 'fail_upload': False}
    class Client:
        def __init__(self, path): self.path = path
        def upload(self, filename, blob):
            if self.path == ORGANIZATION_PATH:
                if state['fail_upload']: raise OSError('synthetic-upload-failure-no-secret')
                state['uploaded'].append(blob)
                directory.consume_blob(self.path, filename, blob)
                if state['during_upload']:
                    callback, state['during_upload'] = state['during_upload'], None
                    callback()
    row = {'id': 'synthetic-native', 'self_uid': directory.uid, 'channel': 'qidian', 'state': 'running'}
    store = SimpleNamespace(list_accounts=lambda channel: [row] if channel == 'qidian' else [])
    def provider(row):
        if state['raise'] is not None: raise state['raise']
        return state['book']
    loop = asyncio.new_event_loop()
    host = module.InstitutionCollectorHost(store=store, bus=None, loop=loop, keys=directory.keys,
        config={'workbench_name': 'synthetic-workbench', 'contract': CONTRACT},
        settings=SimpleNamespace(workbench_id=directory.wb), data_dir=tmp_path / 'producer',
        legacy_inbox_disabled=lambda: True, friends_provider=lambda row: [], organization_provider=provider,
        clock=lambda: directory.now[0], client_factory=Client)
    from server.receiver_ledger import account_lock
    lease = account_lock(host.root / "collector-worker", host.keys.binding(host.workbench, "directory"), blocking=False)
    with lease:
        host._lease = lease
        host.active = True
        try:
            yield SimpleNamespace(module=module, host=host, state=state, receiver=directory,
                publications=lambda: [Codec(directory.keys.binding(directory.wb, 'organization'),
                                           clock=lambda: directory.now[0]).unpack(blob)['payload'] for blob in state['uploaded']])
        finally:
            host.active = False
            host._lease = None
            loop.close()


def test_producer_failure_preserves_success_timestamp_and_sync_generation_then_recovers(producer):
    p = producer; r = p.receiver; host = p.host
    host.metadata_once(); before = r.contacts(); success_stamp = host.publisher.last('organization:organization')
    r.now[0] += 1
    p.state['book'] = {'org_state': 'error', 'org_error': 'ORG_SOURCE_DECRYPT_OR_SCHEMA_ERROR',
                       'org': good_org('must-not-publish-failed-content')}
    host.publisher.request_sync(r.uid, True)
    pending = host.publisher.pending_sync()
    host.metadata_once()
    failure = p.publications()[-1]
    assert failure['state'] == 'error' and failure['error_code'] == 'ORG_SOURCE_DECRYPT_OR_SCHEMA_ERROR'
    assert 'org' not in failure and 'must-not-publish' not in json.dumps(failure)
    assert host.publisher.last('organization:organization') == success_stamp
    assert host.publisher.pending_sync() == pending
    assert r.contacts()['org'] == before['org'] and r.contacts()['org_updated_at'] == before['org_updated_at']
    assert r.contacts()['org_error'] == failure['error_code']
    count = len(p.publications()); r.now[0] += 30
    host.metadata_once()
    assert len(p.publications()) == count and host.publisher.pending_sync() == pending
    r.now[0] += 31; host.metadata_once()
    assert len(p.publications()) == count + 1
    p.state['book'] = {'org_state': 'ready', 'org': good_org('recovered')}; r.now[0] += 1
    host.metadata_once()
    assert host.publisher.pending_sync() == [] and host.publisher.last('organization-error:organization') == 0
    assert r.contacts()['org_state'] == 'ready' and r.contacts()['org_error'] is None
    assert r.contacts()['org']['departments'][0]['name'] == 'recovered'


def test_provider_typed_exception_survives_without_raw_exception_text(producer):
    p = producer; r = p.receiver
    class TypedFailure(RuntimeError):
        code = 'ORG_MAIN_HEADER_INVALID'
        state = 'error'
    p.state['raise'] = TypedFailure('synthetic-private-source-key-do-not-expose')
    p.host.metadata_once()
    assert p.publications()[-1]['error_code'] == TypedFailure.code
    assert p.host.errors['contacts:' + r.uid] == TypedFailure.code
    assert r.contacts()['org_error'] == TypedFailure.code
    assert 'synthetic-private-source-key' not in json.dumps(p.publications()) + json.dumps(p.host.errors)


def test_new_sync_arriving_during_failure_or_recovery_is_not_acknowledged_as_old_request(producer):
    p = producer; r = p.receiver
    p.state['book'] = {'org_state': 'unreported', 'org_error': 'ORG_CREDENTIALS_NOT_CONFIGURED'}
    p.host.publisher.request_sync(r.uid, True)
    old = p.host.publisher.pending_sync()[0]
    p.state['during_upload'] = lambda: p.host.publisher.request_sync(r.uid, True)
    p.host.metadata_once()
    current = p.host.publisher.pending_sync()[0]
    assert current['generation'] == old['generation'] + 1
    p.state['book'] = {'org_state': 'ready', 'org': good_org('recovered')}
    p.state['during_upload'] = lambda: p.host.publisher.request_sync(r.uid, True)
    r.now[0] += 1; p.host.metadata_once()
    newer = p.host.publisher.pending_sync()[0]
    assert newer['generation'] == current['generation'] + 1


def test_failed_error_upload_never_advances_success_or_failure_publication_stamp(producer):
    p = producer; r = p.receiver
    p.host.metadata_once()
    stamp = p.host.publisher.last('organization:organization')
    p.state.update(book={'org_state': 'error', 'org_error': 'ORG_SOURCE_UNAVAILABLE'}, fail_upload=True)
    p.host.publisher.request_sync(r.uid, True); pending = p.host.publisher.pending_sync()
    r.now[0] += 1; p.host.metadata_once()
    assert p.host.publisher.last('organization:organization') == stamp
    assert p.host.publisher.last('organization-error:organization') == 0
    assert p.host.publisher.pending_sync() == pending and len(p.publications()) == 1
