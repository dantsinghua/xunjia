"""2026-11-30 integration fixes: superseded resets are terminal; quarantine listings stay redacted."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.auth import AuthConfig, AuthUser
from tests.cutover.test_session_reset_service import reset_case, B  # noqa: F401  (fixture)


def test_quarantine_listing_never_sends_the_raw_envelope_or_source_token(tmp_path):
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'q.db'), enable_background=False,
                     auth_config=AuthConfig(sso_secret='s', session_secret='t' * 40, state_dir=str(tmp_path / "state")))
    with TestClient(app) as client:
        store = app.state.repository
        binding = SimpleNamespace(workbench_id='wb', account_uid='acct')
        envelope = {'payload': {'peer_id': 'peer-1', 'text': 'synthetic secret body'}}
        qid = store.quarantine_inbound('alice', binding, envelope, 'synthetic-source-token', reason='SYNTHETIC')
        headers = {'Authorization': 'Bearer ' + app.state.auth.issue_token(AuthUser('alice', 'Alice'))}
        response = client.get('/api/negotiation/quarantine', headers=headers)
        assert response.status_code == 200, response.text
        [item] = response.json()['data']
        assert item['quarantine_id'] == qid and item['peer_uid'] == 'peer-1' and item['reason'] == 'SYNTHETIC'
        assert 'envelope' not in item and 'source_token' not in item
        assert 'synthetic-source-token' not in response.text and 'synthetic secret body' not in response.text
        # The store still keeps both for replay.
        assert store.quarantined('alice')[0]['source_token'] == 'synthetic-source-token'


def _supersede(case, *, applied):
    assert case.client.post('/api/im/session-reset', json=case.body).status_code == 200
    with case.app.state.repository.db.transaction() as tx:
        if applied:
            tx.execute("UPDATE xj2_session_reset SET state='local_applied',snapshot_hash=?", ('a' * 64,))
        tx.execute('UPDATE xj2_binding SET version=version+1 WHERE owner_id=?', (B.owner_user_id,))
    case.app.state.session_reset.run_once()
    with case.app.state.repository.db.transaction(write=False) as tx:
        row = dict(tx.execute('SELECT * FROM xj2_session_reset').fetchone())
        binding = dict(tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?', (B.owner_user_id,)).fetchone())
    assert row['state'] == 'superseded'
    return row, binding


@pytest.mark.parametrize('applied', [False, True])
def test_superseded_reset_never_blocks_new_work_as_in_progress(reset_case, applied):
    case = reset_case
    row, binding = _supersede(case, applied=applied)
    store = case.app.state.repository
    with store.db.transaction(write=False) as tx:
        epoch = store.account_epoch(tx, B.owner_user_id, binding['account_uid'],
                                    workbench_id=binding['workbench_id'], require_complete=True)
        applied_reset = store._account_reset(tx, B.owner_user_id, binding['account_uid'],
                                             workbench_id=binding['workbench_id'], applied_only=True)
    if applied:
        # Its local cut stays in force, so older messages do not resurface.
        assert epoch == row['account_epoch'] and applied_reset['reset_id'] == row['reset_id']
    else:
        # A reset that never applied fenced nothing; the account keeps its prior epoch.
        assert epoch < row['account_epoch'] and applied_reset is None


def test_superseded_reset_allows_a_new_reset_request(reset_case):
    case = reset_case
    _, binding = _supersede(case, applied=False)
    again = case.client.post('/api/im/session-reset', json={**case.body, 'request_id': 'synthetic-after-supersede',
                                                             'expected_binding_version': binding['version']})
    assert again.status_code == 200, again.text


NEW_UPGRADE_CODES = ('REVIEW_SCHEMA_NOT_READY', 'REVIEW_INDEX_INCOMPATIBLE', 'QUOTE_INDEX_INCOMPATIBLE',
                     'QUOTE_INDEX_COLUMNS_MISSING', 'QUOTE_INDEX_NOT_READY', 'INSUFFICIENT_DISK_SPACE',
                     'ROLLBACK_BELOW_MINIMUM_VERSION', 'BUNDLE_SIGNATURE_REQUIRED', 'BUNDLE_SIGNATURE_INVALID',
                     'RELEASE_SEQUENCE_INVALID', 'CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS',
                     'CONTROL_ACTIVATION_JOURNAL_INVALID', 'CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')


@pytest.mark.parametrize('code', NEW_UPGRADE_CODES)
def test_new_upgrade_codes_have_chinese_operator_hints(code):
    from server.upgrade_diagnostics import _CODES
    assert any('\u4e00' <= ch <= '\u9fff' for ch in _CODES[code])


def test_legacy_mail_binding_reports_retired_channel_instead_of_ready():
    from server.channel_readiness import ChannelAdmission
    service = SimpleNamespace(repo=SimpleNamespace(binding_for=lambda owner: {'transport': 'mail', 'workbench_id': 'wb', 'account_uid': 'a'}))
    runtime = {'workers': {'dispatch': {'running': True}, 'inbox': {'running': True}}}
    state = ChannelAdmission(service, None, object(), True, runtime).report('alice')
    assert state['ready'] is False and state['code'] == 'TRANSPORT_RETIRED'


def test_session_reset_refuses_a_legacy_mail_binding_with_a_clear_code():
    from server.negotiation.prices import InvalidFact
    from server.session_reset import SessionReset
    reset = SessionReset.__new__(SessionReset)
    reset.transport = SimpleNamespace(adapters={})
    with pytest.raises(InvalidFact, match='TRANSPORT_RETIRED'):
        reset._adapter({'owner_id': 'alice', 'account_uid': 'a', 'workbench_id': 'wb', 'transport': 'mail'})
