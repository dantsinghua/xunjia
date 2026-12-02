"""2026-11-30 review fixes: reset epochs across contexts, orphan resets, public tool limits, ledger API."""
import json

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.auth import AuthConfig
from tests.cutover.test_session_reset_service import reset_case, B  # noqa: F401  (fixture)


def rows(case):
    with case.app.state.repository.db.transaction(write=False) as tx:
        return [dict(r) for r in tx.execute('SELECT * FROM xj2_session_reset ORDER BY account_epoch').fetchall()]


def new_context(case, epoch):
    with case.app.state.repository.db.transaction() as tx:
        binding = tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=?', (B.owner_user_id,)).fetchone()
        prefs = json.loads(binding['config_json'])
        prefs.update(context_id='synthetic-next-context', context_epoch=epoch)
        tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?', (json.dumps(prefs), B.owner_user_id))


def test_reset_after_context_change_continues_account_epoch(reset_case):
    case = reset_case
    first = case.client.post('/api/im/session-reset', json=case.body)
    assert first.status_code == 200 and first.json()['data']['account_epoch'] == 1
    with case.app.state.repository.db.transaction() as tx:
        tx.execute("UPDATE xj2_session_reset SET state='complete'")
    # The collector reports its full-history epoch when the new context activates.
    new_context(case, 1)
    second = case.client.post('/api/im/session-reset', json={**case.body, 'request_id': 'synthetic-second-reset'})
    assert second.status_code == 200, second.text
    assert [row['account_epoch'] for row in rows(case)] == [1, 2]
    request = json.loads(rows(case)[1]['request_json'])
    assert (request['expected_account_epoch'], request['account_epoch']) == (1, 2)


def test_reset_epoch_is_unique_even_when_context_epoch_is_unknown(reset_case):
    case = reset_case
    assert case.client.post('/api/im/session-reset', json=case.body).status_code == 200
    with case.app.state.repository.db.transaction() as tx:
        tx.execute("UPDATE xj2_session_reset SET state='complete'")
    new_context(case, 0)
    response = case.client.post('/api/im/session-reset', json={**case.body, 'request_id': 'synthetic-other'})
    assert response.status_code == 200, response.text
    assert [row['account_epoch'] for row in rows(case)] == [1, 2]


def test_reset_orphaned_by_binding_change_becomes_terminal(reset_case):
    case = reset_case
    assert case.client.post('/api/im/session-reset', json=case.body).status_code == 200
    with case.app.state.repository.db.transaction() as tx:
        tx.execute('UPDATE xj2_binding SET version=version+1 WHERE owner_id=?', (B.owner_user_id,))
    worker = case.app.state.session_reset
    worker.run_once()
    row = rows(case)[0]
    assert row['state'] == 'superseded' and row['code'] == 'SESSION_RESET_BINDING_CHANGED'
    assert row['reset_id'] not in worker._next_attempt
    case.now[0] += 60
    before = rows(case)
    assert worker.run_once() == 0 and rows(case) == before
    with case.app.state.repository.db.transaction(write=False) as tx:
        audit = tx.execute("SELECT COUNT(*) AS n FROM xj2_audit WHERE kind='session_reset_superseded'").fetchone()['n']
    assert audit == 1


@pytest.fixture
def tools_app(tmp_path, monkeypatch):
    monkeypatch.setenv('XUNJIA_TOOL_RATE_PER_MINUTE', '60')
    monkeypatch.setenv('XUNJIA_TOOL_RATE_BURST', '3')
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False,
                     auth_config=AuthConfig(sso_secret='s', session_secret='t' * 40, state_dir=str(tmp_path / "state")))
    with TestClient(app) as client:
        yield client


def test_public_tools_are_rate_limited_per_source(tools_app):
    body = {'schema_version': '1', 'operation': 'current_yield', 'inputs': {'hypothetical': True}}
    statuses = [tools_app.post('/api/agent/tools/bond_calc', json=body).status_code for _ in range(4)]
    assert statuses[:3] == [200, 200, 200] and statuses[3] == 429
    limited = tools_app.post('/api/agent/tools/bond_calc', json=body)
    assert limited.status_code == 429 and limited.json()['code'] == 'TOOL_RATE_LIMITED'


def test_public_tool_body_size_is_bounded(tools_app):
    response = tools_app.post('/api/agent/tools/bond_calc', content=b'{"x":"' + b'a' * 300000 + b'"}',
                              headers={'Content-Type': 'application/json'})
    assert response.status_code == 413


def test_bond_calc_stops_at_compute_budget(monkeypatch):
    import server.bond_cashflows as cashflows
    from server.bond_tools import BondTools
    monkeypatch.setattr(cashflows, 'COMPUTE_BUDGET_SECONDS', 0.0)
    flows = [{'payment_date': '%04d-06-30' % year, 'amount_per_100': '3'} for year in range(2027, 2060)]
    request = {'schema_version': '1', 'operation': 'yield_from_price', 'inputs': {
        'hypothetical': True, 'bond_type': 'fixed', 'settlement_date': '2026-11-30', 'cashflows': flows,
        'convention': 'ACT/365F-compounded-v1', 'compounding_frequency': 1, 'yield_basis': 'maturity',
        'settlement_cashflow': 'exclude', 'price_type': 'dirty', 'price_per_100': '101'}}
    response = BondTools().invoke('bond_calc', request)
    assert response['status'] == 'unsupported'
    assert response['warnings'][0]['code'] == 'COMPUTE_BUDGET_EXCEEDED'


def test_receiver_ledger_exposes_public_execution_boundary_names():
    import server.receiver_ledger as ledger
    import server.transports as transports
    for name in ('ledger_transaction', 'ReplicaBodies', 'ReplicaIdentity', 'replica_locked', 'ReceiverLedger', 'account_lock'):
        assert hasattr(ledger, name)
    assert transports.ReplicaBodies is ledger.ReplicaBodies
    assert transports.ledger_transaction is ledger.ledger_transaction
