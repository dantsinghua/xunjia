"""DPR03/04: independent behavior gates; no native transport is executed."""
from datetime import date, timedelta
from threading import RLock
from types import SimpleNamespace
from pathlib import Path

import pytest

from tests.acceptance.test_remediation_backend_20261102 import (
    setup, submit, receipt, Engine, LimitPolicy, Aggregation,
)
from server.institution_selection import InstitutionSelection
from tests.negotiation_support import command_basis


@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('selected,timing', [('native-B', 5), ('native-B', 15), ('native-A', 5)])
def test_dpr03_reconfirmation_uses_selected_native_proof(tmp_path, selected, timing, explicit):
    store, service, clock = setup(tmp_path / 'proof')
    today = service.trade_day()
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    gid = store.create_group('owner', bond_code='SYN-A', our_side='BUY', target_volume='1000',
                             trade_day=yesterday, policy=LimitPolicy('ABSOLUTE', '3.1'), send_allowed=True)
    mid, tid = store.add_member('owner', gid, account_uid='account', peer_uid='peer')
    store.set_sending('owner', True)
    store.rollover('owner', gid, trade_day=today)
    cmd = service.commands_core.propose('owner', mid, basis=command_basis(service.commands_core, 'owner', mid),
        request_id='reconfirm', proposal={'kind': 'RECONFIRM', 'text': 'Please confirm today'},
        validator=lambda body: body, expires_at=clock() + 120)
    cid = cmd['command_id']
    assert service.commands_core.claim('owner', cid)
    first = clock()
    receipt(service, cid, 'SENT', 'receipt-A', 'native-A', occurred_at=first)
    clock.tick(10)
    receipt(service, cid, 'SENT', 'receipt-B', 'native-B', occurred_at=clock())
    with store.db.transaction(write=False) as tx:
        audit_before = {row['audit_id']: row['data_json'] for row in tx.execute(
            "SELECT audit_id,data_json FROM xj2_audit WHERE entity_id=? AND kind='native_receipt'", (cid,)).fetchall()}
    review = service.commands_core.review('owner', cid)
    service.commands_core.adjudicate('owner', cid, confirmed=True,
        expected_result_hash=review['expected_result_hash'], status='SENT', native_id=selected,
        evidence='Operator verified the selected native identity')

    class Client:
        def analyze(self, snapshot):
            scopes = {message['message_id']: [mid] for message in snapshot['messages']}
            incoming = [message for message in snapshot['messages'] if message['direction'] == 'in']
            if not incoming:
                return {'schema_version': '2.2', 'scopes': scopes, 'observations': []}
            raw = incoming[-1]
            changes = {'price': {'kind': 'YIELD', 'value': '3.20'}, 'volume_wan': '1000',
                       'assertion': 'QUOTE', 'validity': 'ACTIVE', 'finality': 'NEGOTIABLE'}
            if explicit: changes['confirmed_day'] = today
            return {'schema_version': '2.2', 'scopes': scopes, 'observations': [
                {'member_id': mid, 'side': 'ofr', 'changes': changes,
                 'evidence': {key: [raw['message_id']] for key in changes}}]}

    engine = Engine(service, Client(), None, aggregation=Aggregation(0, 0, 1000, 'dpr-regression'))
    engine.analyze_thread('owner', tid, force=True)
    clock.tick(10)
    store.ingest('owner', tid, event_id='reply', source_seq=1, text='SYN-A 3.20出1000万',
                 trade_day=today, occurred_at=first + timing)
    engine.analyze_thread('owner', tid, force=True)
    with store.db.transaction(write=False) as tx:
        member = store._member(tx, 'owner', mid)
    # Root's explicit DPR03 ruling: this batch retains the original native
    # columns. Choosing B invalidates effective proof until a fresh, explicitly
    # authorized native confirmation; B's audit is not silently substituted.
    expected = selected == 'native-A'
    assert member['reconfirm_day'] == (None if expected else today)
    assert store.quote('owner', mid, 'ofr').confirmed_day == (today if expected else None)
    assert member['send_allowed'] == 0, 'Adjudication must leave sending paused'
    with store.db.transaction(write=False) as tx:
        audit_after = {row['audit_id']: row['data_json'] for row in tx.execute(
            "SELECT audit_id,data_json FROM xj2_audit WHERE entity_id=? AND kind='native_receipt'", (cid,)).fetchall()}
    assert audit_before and audit_before.items() <= audit_after.items()
    if selected == 'native-B' and timing == 15 and not explicit:
        store.set_sending('owner', True, member_id=mid)
        fresh = service.commands_core.propose('owner', mid,
            basis=command_basis(service.commands_core, 'owner', mid), request_id='fresh-authorized-confirmation',
            proposal={'kind': 'RECONFIRM', 'text': 'Please confirm again'}, validator=lambda body: body,
            expires_at=clock() + 120)
        assert fresh['state'] == 'QUEUED', fresh
        assert service.commands_core.claim('owner', fresh['command_id'])
        receipt(service, fresh['command_id'], 'SENT', 'fresh-receipt-C', 'native-C', occurred_at=clock())
        clock.tick(1)
        store.ingest('owner', tid, event_id='fresh-reply', source_seq=2, text='SYN-A 3.20出1000万',
                     trade_day=today, occurred_at=clock())
        engine.analyze_thread('owner', tid, force=True)
        assert store.quote('owner', mid, 'ofr').confirmed_day == today


@pytest.mark.parametrize('selected', ['native-A', 'native-B'])
def test_dpr03_verified_sent_projection_must_match_active_native_adjudication(tmp_path, selected):
    store, service, clock = setup(tmp_path / 'projection')
    cid = submit(service)[0]['command_id']
    assert service.commands_core.claim('owner', cid)
    receipt(service, cid, 'SENT', 'receipt-A', 'native-A', occurred_at=clock())
    clock.tick(10)
    receipt(service, cid, 'SENT', 'receipt-B', 'native-B', occurred_at=clock())
    review = service.commands_core.review('owner', cid)
    service.commands_core.adjudicate('owner', cid, confirmed=True,
        expected_result_hash=review['expected_result_hash'], status='SENT', native_id=selected,
        evidence='Operator verified selected native identity')
    row = service.commands_core.get('owner', cid)
    engine = Engine(service, None, None)
    with store.db.transaction(write=False) as tx:
        context = engine._reply_context(tx, 'owner', row['member_id'],
                                        service.commands_core._basis(tx, 'owner', row['member_id'], False))
    if selected == 'native-A':
        assert context['our_quote']['verified_sent'] is True
    else:
        assert not context['our_quote']['verified_sent'] or context['our_quote']['native_id'] == selected
    snapshot = store.claim_analysis('owner', row['thread_id'], force=True)
    assert snapshot is not None
    # Native scope association follows the same effective proof as quotes.
    if selected == 'native-B':
        assert 'out_' + cid not in snapshot['snapshot'].get('known_outbound_scopes', {})


@pytest.mark.parametrize('selected', ['original', 'different'])
def test_dpr03_settlement_question_requires_consistent_selected_send(tmp_path, monkeypatch, selected):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'cutover'))
    from tests.cutover.test_settlement_followup_revision import cash_desk, ask, OWNER
    case = cash_desk(tmp_path)
    cid = ask(case)
    commands = case.service.commands_core
    original = commands.get(OWNER, cid)
    case.now += 10
    commands.receipt(OWNER, cid, account_uid='synthetic-account', peer_uid='synthetic-peer',
        content_hash=original['content_hash'], status='SENT', evidence='conflicting-native-B',
        native_id='native-B', occurred_at=case.now)
    review = commands.review(OWNER, cid)
    commands.adjudicate(OWNER, cid, confirmed=True, expected_result_hash=review['expected_result_hash'],
        status='SENT', native_id=original['native_id'] if selected == 'original' else 'native-B',
        evidence='Operator verified selected native')
    snapshot = case.store.claim_analysis(OWNER, case.thread, force=True)['snapshot']
    member = next(row for row in snapshot['members'] if row['member_id'] == case.member)
    if selected == 'original': assert member['settlement_question']['command_id'] == cid
    else: assert member['settlement_question'] is None


def test_dpr04_unknown_blocks_cross_owner_physical_account_and_peer(tmp_path):
    store, service, clock = setup(tmp_path / 'handoff')
    cid = submit(service)[0]['command_id']
    assert service.commands_core.claim('owner', cid)
    receipt(service, cid, 'UNKNOWN', 'native-still-running')

    class Runtime:
        configured = True
        _lock = RLock()
        from server.institution_runtime import InstitutionRuntime
        _credential_tags = staticmethod(InstitutionRuntime._credential_tags)
        config = {'base_url': 'https://workspace-fixture.invalid'}
        keys = SimpleNamespace(institution_id='isolated-institution', sign_key=b'test-only-wire-key'.ljust(32, b'0'))
        directory = SimpleNamespace(
            account=lambda wb, uid: {'channel': 'qidian', 'account_id': 'slot-' + uid,
                                    'capabilities': ['negotiation-v22-watermark']},
            contacts=lambda wb, uid, owner: {'updated_at': clock(), 'contacts': []})
        def availability(self, wb, uid): return {'ready': True}
        def online(self, wb, uid): return True
        def current_adapter(self, owner): return None
        def adapter(self, owner, wb, uid, preferences):
            return SimpleNamespace(context_ready=True, binding=SimpleNamespace(
                owner_user_id=owner, account_uid=uid, workbench_id=wb))
        def request_context(self, adapter): pass

    selection = InstitutionSelection(store, SimpleNamespace(adapters={}), Runtime())
    selection.select('owner', {'workbench_id': 'workbench', 'account_uid': 'account2', 'expected_version': 1})
    selection.select('other-owner', {'workbench_id': 'workbench', 'account_uid': 'account', 'expected_version': 0})
    store.save_preferences('other-owner', {'context_ready': True})
    new = service.send_direct('other-owner', 'new-request', [dict(code='SYN-A', name='Synthetic',
        our_side='BUY', volume_wan='1000', opening_yield_pct='3.2', limit_yield_pct='3.1',
        step_bp='1', peer_ids=['peer'])])['commands'][0]['command_id']
    assert service.commands_core.claim('other-owner', new) is None
    assert not service.commands_core.execution_permission('other-owner', new)
    assert service.commands_core.get('owner', cid)['state'] == 'UNKNOWN'
    assert all(row['command_id'] != cid for row in service.commands_core.unresolved('other-owner'))
    assert any(row['command_id'] == cid for row in service.commands_core.unresolved('owner'))
