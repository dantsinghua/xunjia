"""Developer regressions: isolated SQLite and synthetic intake only."""
from types import SimpleNamespace

import pytest

from server.db import Transaction
from server.negotiation.engine import Engine
from server.negotiation.runtime import Inbox
from server.negotiation.store import native_sent_at
from tests.acceptance.test_remediation_backend_20261102 import setup, submit, receipt


def manual_frame(service, clock, **changes):
    payload = dict(peer_id='peer', event_id='manual-event', source_seq=1,
                   text='synthetic manual message', trade_day=service.trade_day(),
                   occurred_at=clock(), direction='out', native_id='manual-native')
    payload.update(changes)
    return dict(owner_user_id='owner', account_uid='account', workbench_id='workbench',
                peer_id='peer', kind='event', created_at=clock(),
                manual_fence_id='manual-fence', manual_fence_version=1, payload=payload)


def intake(service, frame):
    binding = SimpleNamespace(owner_user_id='owner', account_uid='account',
                              workbench_id='workbench', channel='qidian')
    return Inbox(service, None).apply(binding, frame)


@pytest.mark.parametrize('replay', ['event', 'native'])
def test_content_failure_keeps_manual_control_durable_and_replay_does_not_pause_resume(tmp_path, monkeypatch, replay):
    store, service, clock = setup(tmp_path/'manual')
    cid = submit(service)[0]['command_id']
    row = service.commands_core.get('owner', cid)
    frame = manual_frame(service, clock)
    execute = Transaction.execute
    def fail_insert(tx, sql, parameters=()):
        if sql.startswith('INSERT INTO xj2_message('):
            raise RuntimeError('synthetic message disk failure')
        return execute(tx, sql, parameters)
    with monkeypatch.context() as patch:
        patch.setattr(Transaction, 'execute', fail_insert)
        with pytest.raises(RuntimeError, match='synthetic message disk failure'):
            intake(service, frame)
    with store.db.transaction(write=False) as tx:
        assert store._member(tx, 'owner', row['member_id'])['send_allowed'] == 0
        assert tx.execute('SELECT COUNT(*) AS n FROM xj2_message').fetchone()['n'] == 0
    assert service.commands_core.get('owner', cid)['state'] == 'CANCELLED'
    store.set_sending('owner', True, member_id=row['member_id'])
    if replay == 'native':
        frame['payload'].update(event_id='echo-event', source_seq=2)
    intake(service, frame)
    with store.db.transaction(write=False) as tx:
        assert store._member(tx, 'owner', row['member_id'])['send_allowed'] == 1


def test_sent_without_native_time_is_delivered_for_text_dedupe_only(tmp_path):
    store, service, clock = setup(tmp_path/'sent')
    cid = submit(service)[0]['command_id']
    assert service.commands_core.claim('owner', cid)
    receipt(service, cid, 'SENT', native_id='native-send')
    row = service.commands_core.get('owner', cid)
    with store.db.transaction(write=False) as tx:
        context = Engine(service, None, None)._reply_context(
            tx, 'owner', row['member_id'],
            service.commands_core._basis(tx, 'owner', row['member_id'], False))
    assert native_sent_at(row) is None
    assert context['our_quote']['verified_sent'] is False
    assert context['our_quote'].get('native_delivered') is True
    assert context['our_quote']['text']


def test_physical_thread_lookup_uses_nonunique_account_peer_index(tmp_path):
    store, service, clock = setup(tmp_path/'index')
    with store.db.transaction(write=False) as tx:
        plan = tx.execute('EXPLAIN QUERY PLAN SELECT thread_id FROM xj2_thread WHERE account_uid=? AND peer_uid=?',
                          ('account', 'peer')).fetchall()
        assert any('SEARCH' in r['detail'] and 'account_uid=? AND peer_uid=?' in r['detail'] for r in plan)
        indexes = tx.execute('PRAGMA index_list(xj2_thread)').fetchall()
        matching = [r for r in indexes if [c['name'] for c in tx.execute('PRAGMA index_info('+r['name']+')').fetchall()] == ['account_uid', 'peer_uid']]
        assert matching and all(r['unique'] == 0 for r in matching)


@pytest.mark.parametrize('scope', ['unknown', 'old-epoch', 'wrong-member', 'altered-body', 'different-adjudication'])
def test_delivery_dedupe_rejects_untrusted_or_unrelated_proof(tmp_path, scope):
    import json
    store, service, clock = setup(tmp_path/'proof')
    cid = submit(service)[0]['command_id']
    assert service.commands_core.claim('owner', cid)
    receipt(service, cid, 'SENT', native_id='native-send')
    row = service.commands_core.get('owner', cid)
    with store.write('owner') as tx:
        if scope == 'unknown':
            tx.execute("UPDATE xj2_command SET state='UNKNOWN' WHERE command_id=?", (cid,))
        elif scope == 'old-epoch':
            tx.execute('UPDATE xj2_command SET account_epoch=-1 WHERE command_id=?', (cid,))
        elif scope == 'wrong-member':
            tx.execute('DELETE FROM xj2_command_member WHERE command_id=?', (cid,))
        elif scope == 'altered-body':
            body = json.loads(row['body_json']); body['text'] = 'tampered text'
            tx.execute('UPDATE xj2_command SET body_json=? WHERE command_id=?', (json.dumps(body), cid))
        else:
            result = json.loads(row['result_json'])
            result['adjudication'] = dict(active=True, status='SENT', native_id='different-native')
            tx.execute('UPDATE xj2_command SET result_json=? WHERE command_id=?', (json.dumps(result), cid))
    with store.db.transaction(write=False) as tx:
        context = Engine(service, None, None)._reply_context(tx, 'owner', row['member_id'], {})
    assert context['our_quote']['native_delivered'] is False
    assert context['our_quote']['verified_sent'] is False


@pytest.mark.parametrize('changed', ['event', 'native'])
def test_failed_content_control_rejects_conflicting_body_without_pausing_resumed_member(tmp_path, monkeypatch, changed):
    from server.negotiation.prices import InvalidFact
    store, service, clock = setup(tmp_path/'conflict')
    cid = submit(service)[0]['command_id']; row = service.commands_core.get('owner', cid)
    frame = manual_frame(service, clock)
    execute = Transaction.execute
    def fail_insert(tx, sql, parameters=()):
        if sql.startswith('INSERT INTO xj2_message('): raise RuntimeError('synthetic failure')
        return execute(tx, sql, parameters)
    with monkeypatch.context() as patch:
        patch.setattr(Transaction, 'execute', fail_insert)
        with pytest.raises(RuntimeError): intake(service, frame)
    store.set_sending('owner', True, member_id=row['member_id'])
    frame['payload']['text'] = 'conflicting manual content'
    if changed == 'native': frame['payload'].update(event_id='new-event', source_seq=2)
    with pytest.raises(InvalidFact): intake(service, frame)
    with store.db.transaction(write=False) as tx:
        assert store._member(tx, 'owner', row['member_id'])['send_allowed'] == 1
        assert tx.execute('SELECT COUNT(*) AS n FROM xj2_message').fetchone()['n'] == 0


def test_control_replay_after_process_reconstruction_stays_idempotent(tmp_path, monkeypatch):
    from server.negotiation.application_store import ApplicationStore
    from server.negotiation.service import Inquiry
    path = tmp_path/'restart'
    store, service, clock = setup(path)
    cid = submit(service)[0]['command_id']; row = service.commands_core.get('owner', cid)
    frame = manual_frame(service, clock)
    execute = Transaction.execute
    def fail_insert(tx, sql, parameters=()):
        if sql.startswith('INSERT INTO xj2_message('): raise RuntimeError('synthetic failure')
        return execute(tx, sql, parameters)
    with monkeypatch.context() as patch:
        patch.setattr(Transaction, 'execute', fail_insert)
        with pytest.raises(RuntimeError): intake(service, frame)
    restarted = ApplicationStore('sqlite:///'+str(path/'review.db'), clock=clock)
    restarted.set_sending('owner', True, member_id=row['member_id'])
    intake(Inquiry(restarted), frame)
    with restarted.db.transaction(write=False) as tx:
        assert restarted._member(tx, 'owner', row['member_id'])['send_allowed'] == 1


def test_missing_physical_index_fails_schema_readiness(tmp_path):
    from server.health import schema_health
    store, _, _ = setup(tmp_path/'health')
    assert schema_health(store)['ready']
    with store.write('owner') as tx: tx.execute('DROP INDEX idx_xj2_thread_physical')
    health = schema_health(store)
    assert not health['ready']
    assert 'xj2_thread.idx_xj2_thread_physical' in health['missing_indexes']


@pytest.mark.parametrize('repeat', [True, False])
def test_engine_after_new_inbound_dedupes_no_time_sent_but_accepts_new_body(tmp_path, repeat):
    import json
    from tests.cutover.test_reference_window_policy import Desk, OWNER, DAY
    from server.negotiation.reply_render import render_reply_plan
    case = Desk(tmp_path/'engine.sqlite')
    with case.store.write(OWNER) as tx:
        tx.execute('UPDATE xj2_group SET plan_json=? WHERE group_id=?',
                   (json.dumps(dict(code='SYN-A', name='SYN-A', opening_yield_pct='3.20', step_bp='2', volume_wan='10000')), case.group))
    case.store.set_sending(OWNER, True)
    incoming = case.inbound('SYN-A 3.10出500万，还可以谈')
    assert case.analyze([case.observation(incoming, price={'kind':'YIELD','value':'3.10'},
        volume_wan='500', assertion='QUOTE', validity='ACTIVE', finality='NEGOTIABLE', confirmed_day=DAY)])['accepted']
    original = '{bond} {own_quote}，您再看看？'
    def answer(context, text):
        return dict(schema_version='2.2', action='SEND', proposal=render_reply_plan(context,
                    dict(kind='REPLY', text=text, question='NONE', quote_value='3.19'))['proposal'])
    case.flows.decide = lambda context: answer(context, original)
    first = case.engine.decide_member(OWNER, case.member)
    assert first['state'] == 'QUEUED'
    commands = case.service.commands_core; cid = first['command_id']
    row = commands.claim(OWNER, cid); assert row
    case.now += 1
    commands.receipt(OWNER, cid, account_uid='synthetic-account', peer_uid='synthetic-peer',
                     content_hash=row['content_hash'], status='SENT', evidence='native-without-time', native_id='native-no-time')
    case.now += 1
    case.inbound('SYN-A 稍等，我再想想', occurred_at=case.now)
    assert case.analyze([])['facts_committed']
    context = case.reply_context()
    assert context['our_quote']['native_delivered'] and not context['our_quote']['verified_sent']
    assert context['our_quote']['sent_at'] is None
    text = original if repeat else '{bond} {own_quote}，我这边等您进一步反馈。'
    case.flows.decide = lambda context: answer(context, text)
    result = case.engine.decide_member(OWNER, case.member)
    assert result['state'] == ('REJECTED' if repeat else 'QUEUED')
    with case.store.db.transaction(write=False) as tx:
        assert tx.execute('SELECT COUNT(*) AS n FROM xj2_command').fetchone()['n'] == (1 if repeat else 2)


def test_explicit_physical_index_migration_is_readonly_unless_applied_and_repeatable(tmp_path):
    from server.negotiation import schema
    migrate = getattr(schema, 'migrate_physical_thread_index', None)
    assert callable(migrate), 'Explicit checked migration entrypoint is required'
    store, _, _ = setup(tmp_path/'migration')
    with store.write('owner') as tx:
        tx.execute('DROP INDEX idx_xj2_thread_physical')
        assert migrate(tx) == dict(ready=False, changed=False)
        assert not any(r['name']=='idx_xj2_thread_physical' for r in tx.execute('PRAGMA index_list(xj2_thread)').fetchall())
        assert migrate(tx, apply=True) == dict(ready=True, changed=True)
        assert migrate(tx, apply=True) == dict(ready=True, changed=False)


@pytest.mark.parametrize('columns, unique', [('account_uid', False), ('account_uid,peer_uid', True)])
def test_index_migration_refuses_incompatible_existing_name(tmp_path, columns, unique):
    from server.negotiation import schema
    migrate = getattr(schema, 'migrate_physical_thread_index', None)
    assert callable(migrate), 'Explicit checked migration entrypoint is required'
    store, _, _ = setup(tmp_path/'incompatible')
    with store.write('owner') as tx:
        tx.execute('DROP INDEX idx_xj2_thread_physical')
        tx.execute('CREATE '+('UNIQUE ' if unique else '')+'INDEX idx_xj2_thread_physical ON xj2_thread('+columns+')')
        with pytest.raises(ValueError, match='PHYSICAL_THREAD_INDEX_INCOMPATIBLE'):
            migrate(tx, apply=True)


def test_concurrent_duplicate_manual_events_apply_control_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store, service, clock = setup(tmp_path/'concurrent')
    cid = submit(service)[0]['command_id']; row = service.commands_core.get('owner', cid)
    frame = manual_frame(service, clock)
    with store.db.transaction(write=False) as tx:
        before = store._member(tx, 'owner', row['member_id'])['control_version']
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: intake(service, frame), range(2)))
    assert len(set(ids)) == 1
    with store.db.transaction(write=False) as tx:
        member = store._member(tx, 'owner', row['member_id'])
        assert member['control_version'] == before + 1
        assert member['send_allowed'] == 0
        assert tx.execute('SELECT COUNT(*) AS n FROM xj2_message').fetchone()['n'] == 1
