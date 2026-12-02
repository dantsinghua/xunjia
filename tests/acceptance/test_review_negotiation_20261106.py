"""Independent review gates: synthetic native events, no transport execution."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json
import sqlite3

import pytest

from tests.acceptance.test_remediation_backend_20261102 import setup, submit
from server.negotiation.runtime import Inbox
from server.negotiation.store import native_sent_at


def human_case(tmp_path):
    store, service, clock = setup(tmp_path / 'human')
    cid = submit(service)[0]['command_id']
    command = service.commands_core.get('owner', cid)
    binding = SimpleNamespace(owner_user_id='owner', account_uid='account',
                              workbench_id='workbench', channel='qidian')
    frame = dict(owner_user_id='owner', account_uid='account', workbench_id='workbench',
        peer_id='peer', kind='event', created_at=clock(),
        manual_fence_id='review-fence', manual_fence_version=1,
        payload=dict(peer_id='peer', event_id='review-human', source_seq=1,
            text='synthetic human takeover', trade_day=service.trade_day(),
            occurred_at=clock(), direction='out', native_id='review-native'))
    return store, service, command, binding, frame


def test_manual_control_survives_content_insert_failure(tmp_path):
    store, service, command, binding, frame = human_case(tmp_path)
    with store.write('owner') as tx:
        tx.execute("CREATE TRIGGER review_reject_content BEFORE INSERT ON xj2_message "
                   "BEGIN SELECT RAISE(ABORT, 'review content unavailable'); END")
    with pytest.raises(sqlite3.DatabaseError, match='review content unavailable'):
        Inbox(service, None).apply(binding, frame)
    with store.db.transaction(write=False) as tx:
        member = store._member(tx, 'owner', command['member_id'])
        assert member['send_allowed'] == 0, 'Content failure must not roll back a trusted human pause'
    assert not service.commands_core.execution_permission('owner', command['command_id'])
    assert service.commands_core.claim('owner', command['command_id']) is None


@pytest.mark.parametrize('new_event', [False, True])
def test_failed_content_replay_after_explicit_resume_does_not_pause_again(tmp_path, new_event):
    store, service, command, binding, frame = human_case(tmp_path)
    with store.write('owner') as tx:
        tx.execute("CREATE TRIGGER review_reject_content BEFORE INSERT ON xj2_message "
                   "BEGIN SELECT RAISE(ABORT, 'review content unavailable'); END")
    with pytest.raises(sqlite3.DatabaseError):
        Inbox(service, None).apply(binding, frame)
    with store.write('owner') as tx:
        tx.execute('DROP TRIGGER review_reject_content')
    store.set_sending('owner', True, member_id=command['member_id'])
    replay = deepcopy(frame)
    if new_event:
        replay['payload'].update(event_id='another-transport-id', source_seq=2)
    # A new Inbox models process reconstruction; no in-memory dedupe may suffice.
    Inbox(service, None).apply(binding, replay)
    with store.db.transaction(write=False) as tx:
        assert store._member(tx, 'owner', command['member_id'])['send_allowed'] == 1
    assert len(store.messages('owner', command['thread_id'])) == 1


def test_physical_peer_lookup_uses_an_index_without_owner_prefix(tmp_path):
    store, service, command, binding, frame = human_case(tmp_path)
    with store.db.transaction(write=False) as tx:
        plan = tx.execute('EXPLAIN QUERY PLAN SELECT thread_id FROM xj2_thread '
                          'WHERE account_uid=? AND peer_uid=?', ('account', 'peer')).fetchall()
    details = ' '.join(row['detail'] for row in plan)
    assert 'SEARCH' in details and 'account_uid=? AND peer_uid=?' in details, details


def test_native_identity_conflict_after_failed_content_never_reapplies_pause(tmp_path):
    store, service, command, binding, frame = human_case(tmp_path)
    with store.write('owner') as tx:
        tx.execute("CREATE TRIGGER review_reject_content BEFORE INSERT ON xj2_message "
                   "BEGIN SELECT RAISE(ABORT, 'review content unavailable'); END")
    with pytest.raises(sqlite3.DatabaseError):
        Inbox(service, None).apply(binding, frame)
    with store.write('owner') as tx:
        tx.execute('DROP TRIGGER review_reject_content')
    store.set_sending('owner', True, member_id=command['member_id'])
    conflict = deepcopy(frame)
    conflict['payload'].update(event_id='conflicting-event', source_seq=2, text='different native content')
    with pytest.raises(ValueError):
        Inbox(service, None).apply(binding, conflict)
    with store.db.transaction(write=False) as tx:
        assert store._member(tx, 'owner', command['member_id'])['send_allowed'] == 1
    assert store.messages('owner', command['thread_id']) == []


@pytest.mark.parametrize('repeat', [True, False])
def test_sent_without_time_deduplicates_body_but_never_proves_financial_time(tmp_path, monkeypatch, repeat):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'cutover'))
    from tests.cutover.test_reference_window_policy import Desk, OWNER, DAY
    from tests.cutover.test_verified_reply_repetition_closure import proposal, ORIGINAL, REPAIRED
    case = Desk(tmp_path / 'untimed.sqlite')
    with case.store.write(OWNER) as tx:
        tx.execute('UPDATE xj2_group SET plan_json=? WHERE group_id=?',
            (json.dumps(dict(code='SYN-A', name='SYN-A', opening_yield_pct='3.20',
                             step_bp='2', volume_wan='10000')), case.group))
    case.store.set_sending(OWNER, True)
    incoming = case.inbound('SYN-A 3.10出500万，还可以谈')
    assert case.analyze([case.observation(incoming, price=dict(kind='YIELD', value='3.10'),
        volume_wan='500', assertion='QUOTE', validity='ACTIVE', finality='NEGOTIABLE',
        confirmed_day=DAY)])['accepted']
    case.flows.decide = lambda ctx: proposal(ctx)
    first = case.engine.decide_member(OWNER, case.member)
    assert first['state'] == 'QUEUED'
    commands = case.service.commands_core
    cid = first['command_id']
    assert commands.claim(OWNER, cid)
    row = commands.get(OWNER, cid)
    commands.receipt(OWNER, cid, account_uid='synthetic-account', peer_uid='synthetic-peer',
        content_hash=row['content_hash'], status='SENT', evidence='synthetic-native-result',
        native_id='review-untimed-native', occurred_at=None)
    assert native_sent_at(commands.get(OWNER, cid)) is None
    assert not case.reply_context()['our_quote']['verified_sent']
    case.now += 1
    case.inbound('SYN-A 稍等，我再想想', occurred_at=case.now)
    assert case.analyze([])['facts_committed']
    case.flows.decide = lambda ctx: proposal(ctx, ORIGINAL if repeat else REPAIRED)
    result = case.engine.decide_member(OWNER, case.member)
    assert result['state'] == ('REJECTED' if repeat else 'QUEUED'), result
    assert native_sent_at(commands.get(OWNER, cid)) is None
