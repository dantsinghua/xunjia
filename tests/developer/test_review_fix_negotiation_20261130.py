"""Targeted regressions for the 2026-11-30 negotiation review fixes.

All databases are temporary SQLite files or an in-process fake PyMySQL module;
models, gateways and native transports are synthetic.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from tests.negotiation_support import store_group

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests' / 'cutover'))

from server import db as db_module  # noqa: E402
from server.channel_readiness import ChannelAdmission  # noqa: E402
from server.db import ConnectionPool, Database  # noqa: E402
from server.negotiation import validation  # noqa: E402
from server.negotiation.application_store import ApplicationStore  # noqa: E402
from server.negotiation.commands import Commands  # noqa: E402
from server.negotiation.prices import InvalidFact, LimitPolicy, Price, Valuation, comparison, valuation_quote  # noqa: E402
from server.negotiation.schema import RETIRED_INDEXES, REVIEW_INDEX_NAMES, TABLES, migrate_review_schema, review_indexes, statements  # noqa: E402
from server.negotiation.service import Inquiry, SubmitRejected  # noqa: E402
from server.negotiation.settings import Settings  # noqa: E402
from server.negotiation.store import Store  # noqa: E402
from tests.negotiation.conftest import World  # noqa: E402
from tests.cutover.test_production_flow import OWNER as OWNER_DESK, desk  # noqa: E402,F401

OWNER = World.owner


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / 'review.sqlite')


def projection(store, owner=OWNER):
    with store.db.transaction(write=False) as tx:
        row = tx.execute('SELECT projection_version FROM xj2_owner WHERE owner_id=?', (owner,)).fetchone()
    return row['projection_version'] if row else 0


# 1. BP boundaries round toward our own limit -------------------------------------------------

@pytest.mark.parametrize('offset,side,expected', [('-5', 'BUY', '2.10'), ('5', 'SELL', '2.19'),
                                                  ('5', 'BUY', '2.20'), ('-5', 'SELL', '2.09')])
def test_bp_boundary_rounds_toward_our_limit_by_side(offset, side, expected):
    value = Valuation('SYN-A', None, '2.1449', 'snapshot-1')
    boundary = LimitPolicy('CHINABOND_BP', offset).resolve(bond_code='SYN-A', valuation=value, our_side=side)
    assert boundary == {'kind': 'YIELD', 'value': expected}
    exact = valuation_quote('2.1449', offset, our_side=side)
    assert str(exact) == expected
    with pytest.raises(InvalidFact):
        LimitPolicy('CHINABOND_BP', offset).resolve(bond_code='SYN-A', valuation=value)


def test_bp_group_creation_refresh_and_rollover_use_group_direction(world):
    policy = LimitPolicy('CHINABOND_BP', '-5')
    value = Valuation('SYN-A', None, '2.1449', 'snapshot-1')
    gid, _mid, _tid = world.make(side='BUY', policy=policy, valuation=value)
    group = lambda: store_group(world.store, OWNER, gid)
    assert json.loads(group()['boundary_json'])['value'] == '2.10'
    assert world.store.refresh_valuation(OWNER, gid, valuation=Valuation('SYN-A', None, '2.1401', 'snapshot-2'),
                                         expected_valuation_date=None)
    assert json.loads(group()['boundary_json'])['value'] == '2.10'
    world.store.rollover(OWNER, gid, trade_day='2026-10-18', valuation=Valuation('SYN-A', None, '2.0012', 'snapshot-3'))
    assert json.loads(group()['boundary_json'])['value'] == '1.96'
    sell, _m, _t = world.make(bond='SYN-S', peer='peer-s', side='SELL', policy=LimitPolicy('CHINABOND_BP', '-5'),
                              valuation=Valuation('SYN-S', None, '2.1449', 'snapshot-4'))
    assert json.loads(store_group(world.store, OWNER, sell)['boundary_json'])['value'] == '2.09'


# 2. Counterparty yields keep their quoted precision ------------------------------------------

def test_counterparty_yield_keeps_four_decimals_and_compares_exactly():
    assert Price('YIELD', '2.1449').value == '2.1449'
    assert Price('YIELD', '3.1').value == '3.10' and Price('YIELD', '3').value == '3.00'
    assert Price('YIELD', '3.1250').value == '3.125'
    with pytest.raises(InvalidFact):
        Price('YIELD', '2.12345')
    # 3.1249 offered is below a BUY minimum of 3.125: never rounded up into eligibility.
    compared = comparison(Price('YIELD', '3.1249'), {'kind': 'YIELD', 'value': '3.125'}, our_side='BUY')
    assert compared['price_eligible'] is False and compared['raw_gap'] == '0.0100'


def _snapshot(text):
    message = {'message_id': 'msg-1', 'text': text, 'direction': 'in', 'ingest_revision': 1, 'historical': 0,
               'kind': 'message', 'trade_day': '2026-10-17'}
    member = {'member_id': 'm-1', 'bond_code': 'SYN-A', 'context': [], 'quotes': {'bid': {}, 'ofr': {}}}
    return {'members': [member], 'messages': [message]}


def test_observation_price_must_match_raw_precision_not_a_rounded_copy():
    aliases = {'syn-a': {'m-1'}}
    def observe(value):
        return {'member_id': 'm-1', 'side': 'ofr', 'changes': {'price': Price('YIELD', value).dump()},
                'evidence': {'price': ['msg-1']}}
    snapshot = _snapshot('SYN-A 3.1449出')
    assert validation.validate_observation(snapshot, observe('3.1449'), aliases)['changes']['price']['value'] == '3.1449'
    with pytest.raises(InvalidFact, match='not supported'):
        validation.validate_observation(snapshot, observe('3.14'), aliases)


# 3. Opening yields beyond the tick are rejected, not silently rounded ---------------------------

def test_opening_yield_beyond_tick_is_rejected(tmp_path):
    service = Inquiry(ApplicationStore('sqlite:///' + str(tmp_path / 'opening.db'), initialize=True))
    item = {'code': 'SYN-A', 'peer_ids': ['peer-a'], 'our_side': 'BUY', 'volume_wan': '1000',
            'opening_yield_pct': '3.125', 'limit_yield_pct': '3.1234', 'step_bp': '1', 'trade_day': '2026-10-17'}
    with pytest.raises(SubmitRejected) as rejected:
        service.normalize_item('owner', item)
    assert rejected.value.code == 'OPENING_YIELD_TICK' and rejected.value.field == 'opening_yield_pct'
    accepted = service.normalize_item('owner', {**item, 'opening_yield_pct': '3.13'})
    assert accepted['plan']['opening_yield_pct'] == '3.13' and accepted['boundary']['value'] == '3.1234'


# 4. Idle loops do not write or bump the projection ---------------------------------------------

def test_write_without_row_change_keeps_projection_and_association_lock_works(world):
    _gid, mid, tid = world.make()
    msg = world.message(tid, 'SYN-A 3.10出')
    world.analyze(tid, {msg: [mid]})
    revision = projection(world.store)
    with world.store.write(OWNER):
        pass
    assert world.commands.mark_unresponsive(OWNER) == []
    world.store.counterparty_capacity(OWNER, 'synthetic-account')
    assert projection(world.store) == revision
    result = world.store.correct_association(OWNER, tid, msg, [mid], revision, 'synthetic correction')
    assert result['facts_recomputed'] and projection(world.store) == revision + 1


def test_mark_unresponsive_reads_before_taking_the_owner_lock(world, monkeypatch):
    world.make()
    opened = []
    original = world.store.write
    monkeypatch.setattr(world.store, 'write', lambda owner: opened.append(owner) or original(owner))
    assert world.commands.mark_unresponsive(OWNER) == []
    assert opened == []


def test_gateway_probe_is_cached_briefly_per_owner():
    probes = []
    adapter = SimpleNamespace(outbound=SimpleNamespace(pending=lambda: probes.append(1)), context_ready=True)
    institution = SimpleNamespace(configured=True, changing=False, current_adapter=lambda owner: adapter,
                                  availability=lambda *args: {'ready': True, 'code': 'READY', 'hint': ''})
    repo = SimpleNamespace(binding_for=lambda owner: {'workbench_id': 'wb', 'account_uid': 'acct'})
    runtime = {'workers': {'dispatch': {'running': True}, 'inbox': {'running': True}}, 'background_errors': {}}
    now = [100.0]
    admission = ChannelAdmission(SimpleNamespace(repo=repo), institution, None, True, runtime, clock=lambda: now[0])
    admission('owner'); admission('owner')
    assert probes == [1]
    now[0] += 2
    admission('owner')
    assert probes == [1, 1]


# 5. Projection reads ---------------------------------------------------------------------------

def test_group_rows_query_count_does_not_grow_per_member(tmp_path, monkeypatch):
    def measure(peers):
        store = ApplicationStore('sqlite:///' + str(tmp_path / f'rows-{peers}.db'), initialize=True)
        store.bind_account('owner', 'acct', 'wb')
        gid = store.create_group('owner', bond_code='SYN-A', our_side='BUY', target_volume='1000',
                                 trade_day='2026-10-17', policy=LimitPolicy('ABSOLUTE', '3.12'))
        for index in range(peers):
            store.add_member('owner', gid, account_uid='acct', peer_uid=f'peer-{index}')
        count = [0]
        original = db_module.Transaction.execute
        def counted(self, sql, parameters=()):
            count[0] += 1
            return original(self, sql, parameters)
        monkeypatch.setattr(db_module.Transaction, 'execute', counted)
        rows = store.group_rows('owner')
        monkeypatch.setattr(db_module.Transaction, 'execute', original)
        assert len(rows[0]['peers']) == peers
        return count[0]
    few, many = measure(2), measure(12)
    # Each additional counterparty thread costs a constant few reads, not 8-12.
    assert many - few <= 3 * 10


def test_sse_reads_only_the_projection_version():
    from server.negotiation.http import router
    reads = []
    store = SimpleNamespace(projection_version=lambda who: reads.append(who) or 7)
    endpoint = next(r.endpoint for r in router(SimpleNamespace(store=store, commands_core=None), None, None, None).routes
                    if r.path == '/api/negotiation/updates')
    async def run():
        async def connected():
            return False
        auth = SimpleNamespace(verify_token=lambda token: SimpleNamespace(user_id='alice'))
        request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(user_id='alice')),
                                  app=SimpleNamespace(state=SimpleNamespace(auth=auth)),
                                  headers={'Authorization': 'Bearer synthetic'}, is_disconnected=connected)
        response = await endpoint(request, after=0)
        frame = await anext(response.body_iterator)
        await response.body_iterator.aclose()
        return frame
    assert 'event: changed' in asyncio.run(run()) and reads == ['alice']


# 7 + 5. Connection pool and consistent MySQL snapshot reads -------------------------------------

class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rowcount = 0
    def execute(self, sql, parameters=()):
        self.connection.log.append(sql)
        if self.connection.fail_execute:
            raise RuntimeError('synthetic execute failure')
    def fetchone(self):
        return None
    def fetchall(self):
        return []
    def close(self):
        pass


class FakeConnection:
    def __init__(self, module):
        self.module, self.log = module, []
        self.closed = self.fail_ping = self.fail_execute = False
        self.server_status = 0
    def cursor(self, *_):
        return FakeCursor(self)
    def ping(self, reconnect):
        assert reconnect is False
        if self.fail_ping:
            raise RuntimeError('synthetic broken connection')
    def begin(self):
        self.log.append('BEGIN')
    def commit(self):
        self.log.append('COMMIT')
    def rollback(self):
        self.log.append('ROLLBACK'); self.server_status = 0
    def close(self):
        self.closed = True


@pytest.fixture
def fake_pymysql(monkeypatch):
    module = ModuleType('pymysql')
    module.cursors = SimpleNamespace(DictCursor=object, SSDictCursor=object)
    module.connections = []
    def connect(**options):
        assert options['init_command'].startswith('SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
        connection = FakeConnection(module)
        module.connections.append(connection)
        return connection
    module.connect = connect
    monkeypatch.setitem(sys.modules, 'pymysql', module)
    return module


def test_pool_reuses_healthy_connections_and_discards_broken_ones(fake_pymysql):
    database = Database('mysql://user:secret@db.invalid/xunjia_business', max_connections=2)
    with database.transaction():
        pass
    with database.transaction():
        pass
    assert len(fake_pymysql.connections) == 1
    first = fake_pymysql.connections[0]
    first.fail_ping = True
    with database.transaction():
        pass
    assert first.closed and len(fake_pymysql.connections) == 2
    second = fake_pymysql.connections[1]
    with pytest.raises(ValueError):
        with database.transaction():
            raise ValueError('synthetic domain rejection')
    assert second.closed and second.log[-1] == 'ROLLBACK'
    with database.transaction():
        fake_pymysql.connections[-1].server_status = 1  # Left inside a transaction.
    leaked = fake_pymysql.connections[-1]
    assert leaked.log[-1] == 'ROLLBACK' and not leaked.closed


def test_pool_is_bounded_and_expires_idle_connections(fake_pymysql):
    now = [0.0]
    opened = []
    pool = ConnectionPool(lambda: opened.append(FakeConnection(fake_pymysql)) or opened[-1],
                          max_connections=1, max_idle_seconds=10, acquire_timeout=0.05, clock=lambda: now[0])
    held = pool.acquire()
    with pytest.raises(RuntimeError, match='DATABASE_POOL_EXHAUSTED'):
        pool.acquire()
    pool.release(held, healthy=True)
    assert pool.acquire() is held
    pool.release(held, healthy=True)
    now[0] = 11
    fresh = pool.acquire()
    assert fresh is not held and held.closed


def test_mysql_snapshot_is_a_read_only_view_without_owner_row_lock(fake_pymysql):
    store = ApplicationStore('mysql://user:secret@db.invalid/xunjia_business')
    assert store.snapshot('owner')['revision'] == 0
    log = fake_pymysql.connections[-1].log
    assert 'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ' in log and 'START TRANSACTION READ ONLY' in log
    assert not any('FOR UPDATE' in sql for sql in log)
    assert store.projection_version('owner') == 0


# 6. Indexes, exact evidence lookup, idempotent migration and retention --------------------------

def test_schema_declares_review_indexes_and_drops_redundant_ones():
    mysql = '\n'.join(statements(True))
    for _table, name, cols in review_indexes():
        assert f'KEY {name} ({cols})' in mysql
    for _table, name in RETIRED_INDEXES:
        assert name not in mysql
    assert len(statements(True)) == len(TABLES) and TABLES[-1] == 'xj2_inbound_quarantine'
    sql = (ROOT / 'sql/oceanbase/007_review_indexes_quarantine.sql').read_text(encoding='utf8')
    assert statements(True)[-1] + ';' in sql
    assert (ROOT / 'sql/oceanbase/001_xunjia_schema_mysql.sql').read_text(encoding='utf8').count('idx_xj2_audit_entity') == 1


def test_review_migration_upgrades_an_old_database_idempotently(tmp_path):
    import sqlite3
    path = tmp_path / 'old.db'
    database = Database('sqlite:///' + str(path))
    old = [sql for sql in statements(False) if 'xj2_inbound_quarantine' not in sql and not sql.startswith('DROP')
           and not any(name in sql for name in REVIEW_INDEX_NAMES)]
    old += ['CREATE INDEX idx_xj2_quote_current ON xj2_quote (member_id,side,revision)',
            'CREATE INDEX idx_xj2_reply_job ON xj2_reply_job (state,lease_until)']
    database.initialize(old)
    with database.transaction() as tx:
        before = migrate_review_schema(tx)
    assert before['ready'] is False and 'xj2_inbound_quarantine' in before['pending'] and 'idx_xj2_quote_current' in before['pending']
    with database.transaction() as tx:
        assert migrate_review_schema(tx, apply=True)['changed'] is True
    with database.transaction() as tx:
        assert migrate_review_schema(tx, apply=True) == {'ready': True, 'changed': False, 'pending': []}
    with sqlite3.connect(path) as connection:
        names = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {'idx_xj2_message_target', 'idx_xj2_audit_entity', 'idx_xj2_quarantine_owner'} <= names
    assert not {'idx_xj2_quote_current', 'idx_xj2_reply_job'} & names
    with database.transaction() as tx:
        tx.execute('DROP INDEX idx_xj2_cmd_expiry')
        tx.execute('CREATE INDEX idx_xj2_cmd_expiry ON xj2_command (expires_at)')
    with database.transaction() as tx, pytest.raises(ValueError, match='REVIEW_INDEX_INCOMPATIBLE:idx_xj2_cmd_expiry'):
        migrate_review_schema(tx, apply=True)


def test_cash_evidence_lookup_never_scans_audit_text(world, monkeypatch):
    _gid, mid, _tid = world.make()
    seen = []
    original = db_module.Transaction.execute
    monkeypatch.setattr(db_module.Transaction, 'execute', lambda self, sql, p=(): seen.append(sql) or original(self, sql, p))
    quote = SimpleNamespace(price=Price('NET_PRICE', '99.1', settlement_date='2026-10-19', computed_yield='2.1234',
                                         calculation_ref='calc-x'))
    with world.store.db.transaction(write=False) as tx:
        assert world.store.cash_evidence_missing(tx, OWNER, mid, 'ofr', quote) is True
    assert seen and not any('LIKE' in sql for sql in seen)


def test_retention_prunes_only_diagnostics_and_old_terminal_snapshots(world):
    _gid, mid, tid = world.make()
    first = world.message(tid, 'SYN-A 3.10出')
    world.analyze(tid, {first: [mid]})
    second = world.message(tid, 'SYN-A 3.11出')
    world.analyze(tid, {second: [mid]})
    with world.store.write(OWNER) as tx:
        world.store.audit(tx, OWNER, 'analysis_duration', 'old-analysis', {'elapsed_ms': 1})
        world.store.audit(tx, OWNER, 'workspace_thread_retired', tid, {'through_revision': -1})
    world.clock.value += 400 * 86400
    assert world.store.prune_retention() == {'audits': 1, 'snapshots': 1}
    with world.store.db.transaction(write=False) as tx:
        kinds = [row['kind'] for row in tx.execute('SELECT kind FROM xj2_audit').fetchall()]
        snapshots = [json.loads(row['snapshot_json']) for row in tx.execute('SELECT snapshot_json FROM xj2_analysis ORDER BY through_revision').fetchall()]
    assert 'workspace_thread_retired' in kinds and 'analysis_duration' not in kinds
    assert snapshots[0]['_pruned'] and snapshots[0]['messages'] == [{'message_id': first}] and len(snapshots[0]['snapshot_hash']) == 64
    assert '_pruned' not in snapshots[1], 'The current committed watermark keeps its full snapshot'
    assert world.store.prune_retention() == {'audits': 0, 'snapshots': 0}
    assert Settings().audit_retention_days == 180 and Settings().snapshot_retention_days == 30


# 9. Poison analysis -> FAILED_REVIEW dead letter, human skip, or regeneration with new input ------

def test_analysis_dead_letters_after_max_attempts_and_can_be_skipped(world):
    _gid, mid, tid = world.make()
    world.message(tid, 'SYN-A poison')
    for attempt in range(1, world.store.settings.analysis_max_attempts + 1):
        job = world.store.claim_analysis(OWNER, tid, force=True)
        assert job and job['attempt'] == attempt
        state = world.store.fail_analysis(OWNER, job['analysis_id'], job['lease_token'], reason='SyntheticError', retry_after_seconds=0)
    assert state == 'FAILED_REVIEW'
    assert world.store.claim_analysis(OWNER, tid, force=True) is None
    with world.store.db.transaction(write=False) as tx:
        dead = world.store.dead_letter(tx, world.store._thread(tx, OWNER, tid))
    assert dead['attempts'] == 5 and dead['failure'] == 'SyntheticError'
    with pytest.raises(InvalidFact, match='ANALYSIS_NOT_FAILED_REVIEW'):
        world.store.skip_failed_analysis(OWNER, tid, analysis_id=dead['analysis_id'], through_revision=99, reason='x')
    result = world.store.skip_failed_analysis(OWNER, tid, analysis_id=dead['analysis_id'],
                                              through_revision=dead['through_revision'], reason='已人工阅读')
    assert result['state'] == 'SKIPPED'
    with world.store.db.transaction(write=False) as tx:
        thread = world.store._thread(tx, OWNER, tid)
        audit = tx.execute("SELECT data_json FROM xj2_audit WHERE kind='analysis_skipped'").fetchone()
    assert thread['analyzed_revision'] == dead['through_revision'] and json.loads(audit['data_json'])['reason'] == '已人工阅读'


def test_dead_letter_rebuilds_a_snapshot_only_with_new_input_and_is_projected(tmp_path):
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'dead.db'), initialize=True,
                             settings=Settings(analysis_max_attempts=1))
    store.bind_account('owner', 'acct', 'wb')
    gid = store.create_group('owner', bond_code='SYN-A', our_side='BUY', target_volume='1000',
                             trade_day='2026-10-17', policy=LimitPolicy('ABSOLUTE', '3.12'))
    mid, tid = store.add_member('owner', gid, account_uid='acct', peer_uid='peer')
    store.ingest('owner', tid, event_id='e1', source_seq=1, text='SYN-A poison', trade_day='2026-10-17')
    job = store.claim_analysis('owner', tid, force=True)
    assert store.fail_analysis('owner', job['analysis_id'], job['lease_token'], reason='Poison') == 'FAILED_REVIEW'
    thread = next(t for t in store.snapshot('owner')['threads'] if t['thread_id'] == tid)
    assert thread['analysis_state'] == 'FAILED_REVIEW' and thread['analysis_dead_letter']['analysis_id'] == job['analysis_id']
    assert store.raw_page('owner', tid)['messages'][0]['analysis_state'] == 'FAILED_REVIEW'
    assert store.claim_analysis('owner', tid, force=True) is None
    store.ingest('owner', tid, event_id='e2', source_seq=2, text='SYN-A 3.10出', trade_day='2026-10-17')
    fresh = store.claim_analysis('owner', tid, force=True)
    assert fresh and fresh['analysis_id'] != job['analysis_id'] and len(fresh['snapshot']['messages']) == 2


# 10. PENDING without a native result becomes UNKNOWN for adjudication --------------------------

def test_pending_past_grace_becomes_unknown_and_can_be_adjudicated(world):
    from server.negotiation.runtime import Dispatcher
    _gid, mid, tid = world.make()
    queued = world.queue(mid)
    assert world.commands.claim(OWNER, queued['command_id'])['state'] == 'PENDING'
    service = SimpleNamespace(store=world.store, commands_core=world.commands,
                              diagnostics=SimpleNamespace(record=lambda *a, **k: None))
    dispatcher = Dispatcher(service, None)
    dispatcher.run_once()
    assert world.commands.get(OWNER, queued['command_id'])['state'] == 'PENDING'
    world.clock.value += 120 + world.store.settings.pending_grace_seconds + 1
    dispatcher.run_once()
    row = world.commands.review(OWNER, queued['command_id'])
    assert row['state'] == 'UNKNOWN'
    assert json.loads(row['result_json'])['receipts'][-1]['evidence'] == 'PENDING_TIMEOUT'
    assert world.commands.adjudicate(OWNER, queued['command_id'], confirmed=True, expected_result_hash=row['expected_result_hash'],
                                     status='FAILED', evidence='人工核对未发送') == 'FAILED'


# 11. Inbound quarantine keeps the full envelope, retries transient errors, holds early edits -----

class FakeAdapter:
    def __init__(self, binding, items):
        self.binding, self.items, self.acked = binding, list(items), []
    def poll(self, limit):
        return [item for item in self.items if item['source_token'] not in self.acked][:limit]
    def ack(self, token):
        self.acked.append(token)


def inbox_fixture(tmp_path, items, *, attempts=5):
    from server.negotiation.runtime import Inbox
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'inbox.db'), initialize=True,
                             settings=Settings(inbound_retry_attempts=attempts))
    store.bind_account('owner', 'acct', 'wb')
    binding = SimpleNamespace(owner_user_id='owner', account_uid='acct', workbench_id='wb', channel='qidian')
    adapter = FakeAdapter(binding, items)
    codes = []
    service = SimpleNamespace(store=store, diagnostics=SimpleNamespace(record=lambda *a, code=None, **k: codes.append(code)),
                              commands_core=None, session_reset=None)
    return Inbox(service, SimpleNamespace(adapters={'a': adapter})), store, adapter, codes


def event(event_id, text, *, seq, kind='message', target=None, extra=None):
    payload = {'peer_id': 'peer-a', 'event_id': event_id, 'source_seq': seq, 'text': text, 'trade_day': '2026-10-17',
               'occurred_at': 1800000000 + seq, 'direction': 'in', 'event_kind': kind, **(extra or {})}
    if target:
        payload['target_event_id'] = target
    return {'source_token': 'tok-' + event_id, 'envelope': {'kind': 'event', 'owner_user_id': 'owner', 'account_uid': 'acct',
            'workbench_id': 'wb', 'peer_id': 'peer-a', 'channel': 'qidian', 'payload': payload}}


def test_rejected_inbound_keeps_complete_envelope_and_can_be_replayed(tmp_path):
    long_text = 'x' * 20001
    inbox, store, adapter, codes = inbox_fixture(tmp_path, [event('e1', long_text, seq=1)])
    assert inbox.poll_once() == 1 and adapter.acked == ['tok-e1'] and 'INBOUND_QUARANTINED' in codes
    held = store.quarantined('owner')
    assert len(held) == 1 and held[0]['state'] == 'QUARANTINED'
    assert held[0]['envelope']['payload']['text'] == long_text and held[0]['source_token'] == 'tok-e1'
    with pytest.raises(InvalidFact):
        inbox.replay('owner', held[0]['quarantine_id'])
    assert store.resolve_quarantine('owner', held[0]['quarantine_id'], 'DISCARDED')
    assert store.quarantined('owner', state='DISCARDED')[0]['quarantine_id'] == held[0]['quarantine_id']


def test_transient_type_errors_are_retried_without_ack_then_quarantined(tmp_path, monkeypatch):
    inbox, store, adapter, codes = inbox_fixture(tmp_path, [event('e1', 'SYN-A 3.10出', seq=1)], attempts=2)
    calls = []
    def broken(binding, envelope):
        calls.append(1)
        raise TypeError('synthetic transient fault')
    monkeypatch.setattr(inbox, 'apply', broken)
    assert inbox.poll_once() == 0 and adapter.acked == [] and codes == ['BUSINESS_INGEST_RETRY']
    assert inbox.poll_once() == 1 and adapter.acked == ['tok-e1']
    assert store.quarantined('owner')[0]['reason'].startswith('RETRY_EXHAUSTED')


def test_edit_before_its_target_is_held_and_applied_when_the_target_arrives(tmp_path):
    edit = event('e2', 'SYN-A 3.12出', seq=2, kind='edit', target='e1')
    inbox, store, adapter, codes = inbox_fixture(tmp_path, [edit])
    assert inbox.poll_once() == 1 and 'INBOUND_TARGET_PENDING' in codes
    assert store.quarantined('owner', state='WAITING_TARGET')[0]['target_event_id'] == 'e1'
    adapter.items.append(event('e1', 'SYN-A 3.10出', seq=1))
    assert inbox.poll_once() == 1
    assert store.quarantined('owner', state='REPLAYED')[0]['target_event_id'] == 'e1'
    with store.db.transaction(write=False) as tx:
        rows = tx.execute('SELECT event_id,kind,target_id FROM xj2_message ORDER BY ingest_revision').fetchall()
    assert [(row['event_id'], row['kind']) for row in rows] == [('e1', 'message'), ('e2', 'edit')] and rows[1]['target_id']


# 12. Submission holds the shared collector lock only while reading the context ------------------

def test_submission_runs_io_outside_the_collector_lock_and_fences_at_commit(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.negotiation.http import router
    lock = threading.Lock()
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'submit.db'), initialize=True)
    store.bind_account('owner', 'acct', 'wb')
    store.save_preferences('owner', {'context_id': 'ctx-1'})
    seen = {}
    class Service:
        def manual_send(self, owner, peer, text, request_id, *, binding_fence):
            seen.update(locked=lock.locked(), fence=binding_fence)
            return {'status': 'queued'}
    collector = SimpleNamespace(_lock=lock, configured=True)
    app = FastAPI()
    @app.middleware('http')
    async def user(request, call_next):
        request.state.user = SimpleNamespace(user_id='owner', display_name='Synthetic')
        return await call_next(request)
    app.include_router(router(SimpleNamespace(store=store, commands_core=None, **{'manual_send': Service().manual_send}),
                              None, None, None, collector_selection=collector))
    with TestClient(app) as client:
        response = client.post('/api/monitor/send', json={'cp': 'peer-a', 'text': 'hi', 'request_id': 'r1'},
                               headers={'X-Xunjia-Context': 'ctx-1'})
    assert response.status_code == 200, response.text
    assert seen['locked'] is False and seen['fence'] == {'account_uid': 'acct', 'workbench_id': 'wb', 'version': 1, 'context_id': 'ctx-1'}
    binding = {'account_uid': 'acct', 'workbench_id': 'wb', 'version': 2, 'config_json': json.dumps({'context_id': 'ctx-1'})}
    with pytest.raises(SubmitRejected) as rejected:
        Inquiry._require_fence(binding, seen['fence'])
    assert rejected.value.code == 'ACCOUNT_CONTEXT_CHANGED'


# 13. Engine schedules one slot per owner across a bounded pool ----------------------------------

def test_engine_runs_different_owners_concurrently_and_one_owner_in_order(tmp_path):
    from server.negotiation.engine import Engine
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'pool.db'), initialize=True)
    service = SimpleNamespace(store=store, commands_core=Commands(store))
    engine = Engine(service, None, None, workers=2)
    started, release, order = threading.Barrier(2, timeout=5), threading.Event(), []
    def slow(owner, label):
        def run():
            if label.endswith('1'):
                started.wait()
            order.append(label)
            return label
        return owner, run
    results = engine._per_owner([slow('a', 'a1'), slow('b', 'b1'), slow('a', 'a2')])
    assert results == ['a1', 'b1', 'a2'] and order.index('a1') < order.index('a2')
    engine.close()
    with pytest.raises(InvalidFact):
        Engine(service, None, None, workers=0)


# 14. Batch confirmation checks capacity once, not once per new member ----------------------------

def test_batch_commit_checks_peer_capacity_once(tmp_path, monkeypatch):
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'batch.db'), initialize=True)
    store.bind_account('owner', 'acct', 'wb')
    service = Inquiry(store)
    calls = []
    original = store._active_peers
    monkeypatch.setattr(store, '_active_peers', lambda *args: calls.append(1) or original(*args))
    items = [{'code': f'SYN-{i}', 'peer_ids': [f'peer-{j}' for j in range(5)], 'our_side': 'BUY', 'volume_wan': '1000',
              'opening_yield_pct': '3.20', 'limit_yield_pct': '3.12', 'step_bp': '1', 'trade_day': service.trade_day()}
             for i in range(4)]
    result = service.send_direct('owner', 'direct-1', items)
    assert len(result['group_ids']) == 4 and len(result['commands']) == 5
    assert len(calls) <= 2


# 8 + 16. Reply retries back off and dead-letter; one verified-send rule -------------------------

def test_retry_delay_is_exponential_and_bounded():
    settings = Settings()
    assert [settings.retry_delay(n) for n in (1, 2, 3, 5, 6, 30)] == [2, 4, 8, 32, 60, 60]


def test_verified_native_send_requires_current_matching_native_message():
    from server.negotiation.store import json_digest, verified_native_send
    body = {'kind': 'REPLY', 'text': 'SYN-A 3.19%收'}
    command = {'state': 'SENT', 'native_id': 'n-1', 'result_json': '{}', 'body_json': json.dumps(body),
               'content_hash': json_digest(body), 'sent_at': 10.0, 'account_epoch': 2, 'thread_id': 't'}
    message = {'direction': 'out', 'kind': 'message', 'thread_id': 't', 'historical': 0, 'native_id': 'n-1',
               'text': body['text'], 'trade_day': '2026-10-17'}
    assert verified_native_send(command, message, epoch=2, trade_day='2026-10-17') == {'sent_at': 10.0}
    for change in ({'historical': 1}, {'text': 'other'}, {'trade_day': '2026-10-16'}, {'thread_id': 'x'}):
        assert verified_native_send(command, {**message, **change}, epoch=2, trade_day='2026-10-17') is None
    assert verified_native_send(command, message, epoch=3) is None
    conflicted = {**command, 'result_json': json.dumps({'conflict': True})}
    assert verified_native_send(conflicted, message, epoch=2) is None


def test_reply_retry_backs_off_then_fails_review_and_pauses_member(desk):
    from tests.cutover.test_reply_text_repair import reply_case
    case = reply_case(desk)
    engine = case.app.state.negotiation_engine
    mid = case.peer['member_id']
    def broken(_context):
        raise RuntimeError('synthetic model outage')
    case.flows.decide = broken
    delays = []
    for attempt in range(1, engine.store.settings.reply_max_attempts + 1):
        result = engine.decide_member(OWNER_DESK, mid)
        assert result['attempts'] == attempt
        with engine.store.db.transaction(write=False) as tx:
            job = tx.execute('SELECT state,lease_until FROM xj2_reply_job WHERE member_id=?', (mid,)).fetchone()
        delays.append(job['lease_until'] - case.clock.value)
        assert engine.decide_member(OWNER_DESK, mid) is None, 'Backoff holds the job until its retry time'
        case.clock.value = job['lease_until'] + 0.1
    assert result['state'] == 'FAILED_REVIEW' and job['state'] == 'FAILED_REVIEW'
    assert delays[:4] == [2, 4, 8, 16]
    assert engine.decide_member(OWNER_DESK, mid) is None
    peer = next(p for g in case.app.state.repository.group_rows(OWNER_DESK) for p in g['peers'] if p['member_id'] == mid)
    assert not peer['send_allowed']
    with engine.store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT 1 FROM xj2_decision WHERE member_id=? AND state='FAILED_REVIEW'", (mid,)).fetchone()
        assert tx.execute("SELECT 1 FROM xj2_audit WHERE kind='reply_job_failed_review'").fetchone()


def test_rejected_reply_job_is_terminal_for_the_same_basis(desk):
    from tests.cutover.test_reply_text_repair import reply_case
    case = reply_case(desk)
    engine = case.app.state.negotiation_engine
    case.flows.bad_reply = True
    assert engine.decide_member(OWNER_DESK, case.peer['member_id'])['state'] == 'REJECTED'
    case.clock.value += 3600
    calls = len(case.flows.reply_calls)
    assert engine.decide_member(OWNER_DESK, case.peer['member_id']) is None and len(case.flows.reply_calls) == calls


# 18 + 20-23. Test-only switches, settings, chatflow numbers, strategy input, bond-code boundary ---

def test_plain_store_requires_explicit_unbound_thread_opt_in(tmp_path):
    url = 'sqlite:///' + str(tmp_path / 'unbound.db')
    fixture = Store(url, initialize=True, allow_unbound_threads=True)
    gid = fixture.create_group('owner', bond_code='SYN-A', our_side='BUY', target_volume='10', trade_day='2026-10-17',
                               policy=LimitPolicy('ABSOLUTE', '3.12'))
    _mid, tid = fixture.add_member('owner', gid, account_uid='acct', peer_uid='peer')
    with pytest.raises(InvalidFact):
        Store(url).messages('owner', tid)
    assert fixture.messages('owner', tid) == []
    from server.negotiation.service import Inquiry as service_class
    assert not hasattr(service_class, 'status_commands')
    import server.negotiation.chatflow as chatflow
    assert not hasattr(chatflow, '_http_error_code')


def test_settings_carry_former_magic_constants_and_validate_env():
    value = Settings.from_env({'XUNJIA_NEGOTIATION_COMMAND_TTL_SECONDS': '90', 'XUNJIA_NEGOTIATION_ENGINE_WORKERS': '2'})
    assert value.command_ttl_seconds == 90 and value.engine_workers == 2
    defaults = Settings()
    assert (defaults.retry_seconds, defaults.unresponsive_seconds, defaults.preview_ttl_seconds, defaults.max_active_counterparties,
            defaults.page_size, defaults.receipt_window) == (5, 3600, 900, 50, 100, 64)
    with pytest.raises(InvalidFact):
        Settings.from_env({'XUNJIA_NEGOTIATION_PAGE_SIZE': '0'})


def test_chatflow_json_numbers_stay_exact_decimals():
    from decimal import Decimal
    from server.negotiation.chatflow import json_object
    from server.negotiation.store import encoded
    value = json_object('{"quote": 3.105, "n": 1}')
    assert value == {'quote': Decimal('3.105'), 'n': 1} and encoded(value) == '{"n":1,"quote":"3.105"}'
    with pytest.raises(InvalidFact):
        json_object('{"a": NaN}')


@pytest.mark.parametrize('body,ok', [({'template_id': 'p', 'step_bp': '0'}, False), ({'template_id': 'p', 'step_bp': '-1'}, False),
                                     ({'template_id': '', 'step_bp': '1'}, False), ({'template_id': 'p', 'step_bp': '1', 'system': {'x': 1}}, False),
                                     ({'template_id': 'p', 'step_bp': '1', 'strict_match': 'yes'}, False),
                                     ({'template_id': 'p' * 65, 'step_bp': '1'}, False),
                                     ({'template_id': 'p', 'step_bp': 2, 'owner_user_id': 'other', 'system': {'s1_round_lot_wan': 1000}}, True)])
def test_strategy_input_is_validated_and_only_known_fields_persist(tmp_path, body, ok):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.negotiation.http import router
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'strategy.db'), initialize=True)
    store.bind_account('owner', 'acct', 'wb')
    app = FastAPI()
    @app.middleware('http')
    async def user(request, call_next):
        request.state.user = SimpleNamespace(user_id='owner', display_name='Synthetic')
        return await call_next(request)
    @app.exception_handler(InvalidFact)
    async def invalid(_request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({'ok': False, 'hint': str(exc)}, status_code=400)
    app.include_router(router(SimpleNamespace(store=store, commands_core=None), None, None, None))
    with TestClient(app) as client:
        response = client.post('/api/strategy', json=body)
    assert (response.status_code == 200) is ok, response.text
    if ok:
        assert set(store.preferences('owner')['strategy']) == {'template_id', 'step_bp', 'system'}


def test_bond_code_must_be_a_whole_token():
    from server.negotiation.validation import names_bond
    assert names_bond('240001 3.10出', '240001') and names_bond('请看240001.IB', '240001.IB')
    assert not names_bond('240001.IB 3.10出', '240001') and not names_bond('2400011 3.10出', '240001')


# 24 + 25. Dify node imports and one generator for every exported DSL ----------------------------

def test_every_exported_dsl_is_regenerated_byte_for_byte_by_one_builder():
    from dify.negotiation_v22.build import exports
    from dify.site_workflows.build import SITE_MODEL, SITE_PROVIDER, build as site_build
    rendered = exports()
    assert set(rendered) == {f'dify/{folder}/v22-{stage}.yml' for folder in ('chatflow_0153', 'chatflow_1171')
                             for stage in ('analysis', 'reply')} | {f'dify/site_workflows/{s}.yml' for s in ('analysis', 'reply')}
    for path, text in rendered.items():
        assert (ROOT / path).read_text(encoding='utf8') == text, path
    other = site_build('analysis', provider='site/provider', model='Other-Model')
    model = next(n for n in other['workflow']['graph']['nodes'] if n['id'] == 'model')['data']['model']
    assert (model['provider'], model['name']) == ('site/provider', 'Other-Model') and SITE_MODEL == 'DeepSeek-V4' and SITE_PROVIDER


def test_dify_node_sources_have_no_unused_project_imports():
    import ast
    for name in ('node_code.py', 'analysis_references.py', 'context_projection.py'):
        tree = ast.parse((ROOT / 'dify/negotiation_v22' / name).read_text(encoding='utf8'))
        imported = {alias.asname or alias.name.split('.')[0] for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
                    for alias in node.names}
        used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        exported = {'analysis_reference_maps', 'compact_context', 'validate_result', 'decode_model_output', 'parse_object'}
        assert imported - used - exported == set(), name


def test_deploy_review_migration_runs_separately_from_the_006_physical_index(tmp_path):
    sys.path.insert(0, str(ROOT / 'deploy'))
    import physical_thread_migration as migration
    database = Database('sqlite:///' + str(tmp_path / 'deploy.db'))
    database.initialize([sql for sql in statements(False) if 'xj2_inbound_quarantine' not in sql and not sql.startswith('DROP')
                         and not any(name in sql for name in REVIEW_INDEX_NAMES)])
    class Connection:
        def __init__(self):
            self.raw = database._sqlite_connection()
        def cursor(self):
            raise AssertionError('Only migrate_review_schema statements are expected')
    with database.transaction() as tx:
        assert migrate_review_schema(tx)['ready'] is False
    assert callable(migration.run_review) and migration.REVIEW_DDL.endswith('007_review_indexes_quarantine.sql')
    assert (ROOT / migration.REVIEW_DDL).is_file()
