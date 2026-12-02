"""Independent organization failure wire/projection contracts; synthetic data only."""
from collections import deque
import json
from types import SimpleNamespace
import pytest
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import CONTRACT, ORGANIZATION_PATH, InstitutionKeys, account_paths
from relay.institution_directory import InstitutionDirectory
from relay.protocol import Codec, envelope


@pytest.fixture
def directory(tmp_path):
    now = [1800000000.0]
    keys = InstitutionKeys.from_auth(GatewayAuth('synthetic-org-contract', b'0' * 16))
    directory = InstitutionDirectory(tmp_path / 'directory.db', keys, clock=lambda: now[0])
    wb, uid = 'synthetic-wb', 'synthetic-account'
    binding = keys.binding(wb, 'directory')
    directory.put(envelope(binding, 'manifest', {'contract': CONTRACT, 'op': 'directory',
        'revision': 1, 'updated_at': now[0], 'accounts': [{'account_uid': uid, 'account_id': 'synthetic-native',
        'channel': 'qidian', 'online': True, 'paths': account_paths(wb, uid), 'capabilities': []}]},
        message_id='synthetic-directory-1', created_at=now[0], expires_at=now[0] + 3600))
    queue = deque()
    class Channel:
        path = ORGANIZATION_PATH
        def pending(self): return len(queue)
        def download(self): return queue.popleft() if queue else None
    revision = [0]
    def publish(state, *, org=None, code=None):
        revision[0] += 1
        payload = {'contract': CONTRACT, 'op': 'organization', 'revision': revision[0],
                   'updated_at': now[0], 'state': state}
        if org is not None: payload['org'] = org
        if code is not None: payload['error_code'] = code
        binding = keys.binding(wb, 'organization')
        message = envelope(binding, 'manifest', payload, message_id='synthetic-org-' + str(revision[0]),
                           created_at=now[0], expires_at=now[0] + 3600)
        blob = Codec(binding, clock=lambda: now[0]).pack(message)
        queue.append(SimpleNamespace(name='synthetic-organization.bin', content=blob))
        assert directory.consume(Channel()) == 1
        return payload
    def consume_blob(path, name, blob):
        queue.append(SimpleNamespace(name=name, content=blob))
        assert path == ORGANIZATION_PATH
        return directory.consume(Channel())
    return SimpleNamespace(store=directory, now=now, keys=keys, publish=publish, consume_blob=consume_blob,
                           wb=wb, uid=uid, contacts=lambda: directory.contacts(wb, uid, 'synthetic-viewer'))


def good_org(label='last-good'):
    return {'departments': [{'id': 'synthetic-department', 'name': label, 'parent_id': ''}],
            'members': [{'uin': 'synthetic-person', 'name': label, 'department_id': 'synthetic-department'}]}


def test_exact_safe_failure_code_crosses_authenticated_wire_without_erasing_good_cache(directory):
    directory.publish('ready', org=good_org())
    before = directory.contacts()
    directory.now[0] += 5
    directory.publish('error', code='ORG_DECRYPT_HEADER_INVALID')
    after = directory.contacts()
    assert after['org_error'] == 'ORG_DECRYPT_HEADER_INVALID'
    assert after['org_state'] == 'error'
    assert after['org'] == before['org'] and after['org_updated_at'] == before['org_updated_at']


@pytest.mark.parametrize('state', ['error', 'unreported'])
def test_failure_without_success_cache_never_fabricates_empty_organization(directory, state):
    directory.publish(state, code='ORG_CREDENTIALS_NOT_CONFIGURED')
    result = directory.contacts()
    assert result['org_state'] == 'error' and result['org_state'] != 'empty'
    assert result['org'] == {} and result['org_updated_at'] is None
    assert result['org_error'] == 'ORG_CREDENTIALS_NOT_CONFIGURED'


@pytest.mark.parametrize('code', [None, 'synthetic-private-detail', 'ORG_BAD\nsynthetic-secret',
                                 'ORG_' + 'X' * 76, 17, {'secret': 'synthetic'}])
def test_invalid_error_code_is_not_exposed(directory, code):
    directory.publish('error', code=code)
    result = directory.contacts()
    assert result['org_error'] == 'ORGANIZATION_REFRESH_FAILED'
    assert 'synthetic-private-detail' not in json.dumps(result) and 'synthetic-secret' not in json.dumps(result)


@pytest.mark.parametrize('state', ['ready', 'empty'])
def test_successful_new_snapshot_clears_error_and_replaces_old_cache(directory, state):
    directory.publish('ready', org=good_org())
    directory.now[0] += 5
    directory.publish('error', code='ORG_SOURCE_DECRYPT_OR_SCHEMA_ERROR')
    directory.now[0] += 5
    org = good_org('recovered') if state == 'ready' else {'departments': [], 'members': []}
    directory.publish(state, org=org)
    result = directory.contacts()
    assert result['org'] == org and result['org_state'] == state
    assert result['org_updated_at'] == directory.now[0] and result['org_error'] is None
