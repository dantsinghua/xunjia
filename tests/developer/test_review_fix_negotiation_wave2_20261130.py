"""Targeted regressions for the second 2026-11-30 negotiation review wave.

The golden fixture was produced by the code before the long functions were split:
inputs are calls recorded from the regression suite plus synthetic variants that
reach every reachable line. Prompt texts are compared by SHA-256 of their bytes.
"""
from __future__ import annotations

import hashlib
import io
import json
import lzma
import sys
from decimal import Decimal
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from dify.negotiation_v22 import build as dify_build
from dify.negotiation_v22.prompts import select_system_prompt
from server.negotiation.application_store import ApplicationStore
from server.negotiation.commands import Commands
from server.negotiation.http import router
from server.negotiation.prices import InvalidFact
from server.negotiation.reply_render import render_reply_plan
from server.negotiation.service import Inquiry, SubmitRejected
from server.negotiation.store import Store
from server.negotiation.validation import validate_observation
from tests.negotiation.conftest import World
from tests.negotiation_support import command_basis, store_group

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests' / 'cutover'))
from tests.cutover.test_production_flow import OWNER as DESK_OWNER, confirm, desk, draft  # noqa: E402,F401
GOLDEN = ROOT / 'tests/fixtures/negotiation_wave2_golden_20261130.json.xz'
FUNCTIONS = {'render_reply_plan': render_reply_plan, 'validate_observation': validate_observation,
             'select_system_prompt': select_system_prompt}


@cache
def golden():
    return json.loads(lzma.decompress(GOLDEN.read_bytes()))


def decode(value):
    if isinstance(value, list):
        return [decode(v) for v in value]
    if isinstance(value, dict):
        if len(value) == 1:
            (key, item), = value.items()
            if key == '__golden_tuple__':
                return tuple(decode(v) for v in item)
            if key == '__golden_set__':
                return {decode(v) for v in item}
            if key == '__golden_decimal__':
                return Decimal(item)
            if key == '__golden_dict__':
                return {decode(k): decode(v) for k, v in item}
        return {k: decode(v) for k, v in value.items()}
    return value


def encode(value):
    if isinstance(value, dict):
        return {str(k): encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if isinstance(value, Decimal):
        return {'__golden_decimal__': str(value)}
    if isinstance(value, (set, frozenset)):
        return sorted(encode(v) for v in value)
    return value


def outcome(fn, args, *, digest=False):
    try:
        result = fn(**decode(args))
    except Exception as exc:  # noqa: BLE001 - the golden records every outcome
        return {'error': [type(exc).__name__, str(exc)]}
    if digest:
        return {'sha256': hashlib.sha256(result.encode()).hexdigest()}
    return {'result': encode(result)}


def mismatches(name, fn, entries):
    return [index for index, (args, expected) in enumerate(entries)
            if outcome(fn, args, digest=name == 'select_system_prompt') != expected]


@pytest.mark.parametrize('name', sorted(FUNCTIONS))
def test_split_function_matches_pre_refactor_golden_byte_for_byte(name):
    entries = golden()[name]
    assert len(entries) > 2000
    assert mismatches(name, FUNCTIONS[name], entries) == []


def node_namespace(stage, node):
    document = dify_build.build(stage, version='1.17.1', provider='test/provider', model='test-model')
    code = next(n['data']['code'] for n in document['workflow']['graph']['nodes'] if n['id'] == node)
    namespace = {}
    exec(compile(code, f'<dify-{stage}-{node}>', 'exec'), namespace)  # noqa: S102 - checked-in node source
    return namespace


@pytest.mark.parametrize('stage', ['analysis', 'reply'])
def test_inlined_projection_node_selects_the_same_prompt_bytes(stage):
    selector = node_namespace(stage, 'context')['select_system_prompt']
    entries = [entry for entry in golden()['select_system_prompt'] if entry[0]['stage'] == stage]
    assert len(entries) > 100
    assert mismatches('select_system_prompt', selector, entries) == []


def test_inlined_contract_node_renders_the_same_reply_plans():
    renderer = node_namespace('reply', 'contract')['render_reply_plan']
    assert mismatches('render_reply_plan', renderer, golden()['render_reply_plan']) == []


def test_projection_node_carries_only_the_prompt_selection_closure():
    code = node_namespace('reply', 'context')
    assert {'_prompt_reply_first', '_prompt_repair_task', '_REPAIR_TASKS', '_REPAIR_OUTPUT_SHAPES'} <= set(code)
    assert not {'ANALYSIS', 'REPLY', 'COMMON', 'B_PROTOCOL_NOTES', 'CALC_EXAMPLE'} & set(code)
    assert set(code['_SYSTEMS']) == {'reply'}


def test_build_rejects_a_silently_shadowed_node_definition():
    with pytest.raises(ValueError, match='duplicate top-level definition'):
        dify_build._require_unique_definitions('def a():pass\nX=1\ndef a():pass\n', 'node')
    assert dify_build._require_unique_definitions('X="a"\nX+="b"\n', 'node')


def test_checked_in_dsl_matches_the_current_contract_sources():
    for relative, text in dify_build.exports().items():
        assert (ROOT / relative).read_text(encoding='utf8') == text, relative


def test_parse_object_is_imported_from_its_definition_only():
    from dify.negotiation_v22 import node_code, result_validation
    assert not hasattr(node_code, 'parse_object') and callable(result_validation.parse_object)
    assert 'parse_object' in node_namespace('analysis', 'contract')['main'].__code__.co_names


# Retired mail route -----------------------------------------------------------------------------

def set_transport(store, route):
    with store.db.transaction() as tx:
        tx.execute('UPDATE xj2_binding SET transport=? WHERE owner_id=?', (route, DESK_OWNER))


def test_only_the_oss_route_can_be_bound_or_selected(tmp_path):
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'route.db'), initialize=True)
    with pytest.raises(InvalidFact, match='Unsupported route'):
        store.bind_account('owner', 'acct', 'wb', 'mail')
    binding = store.bind_account('owner', 'acct', 'wb')
    assert binding['transport'] == 'oss'
    with pytest.raises(InvalidFact, match='Unsupported transport'):
        store.switch_transport('owner', 'mail', binding['version'])
    assert store.binding_for('owner') == binding


def test_legacy_mail_binding_reads_as_retired_and_never_submits(desk):
    app, client, _flows, transport, _clock = desk
    store = app.state.repository
    set_transport(store, 'mail')
    assert store.binding_for(DESK_OWNER)['transport'] == 'mail'
    links = client.get('/api/im/links')
    assert links.status_code == 200
    view = links.json()['data']
    assert view['code'] == 'TRANSPORT_RETIRED' and [link['mode'] for link in view['links']] == ['oss']
    contacts = client.get('/api/im/contacts')
    assert contacts.status_code == 400 and contacts.json()['hint'].startswith('TRANSPORT_RETIRED')
    preview = draft(client)
    rejected = client.post('/api/im/rfq/send', json={'batch_id': preview['batch_id'],
                                                     'expected_version': preview['version'], 'request_id': 'mail'})
    assert rejected.status_code == 400
    assert rejected.json()['code'] == 'TRANSPORT_RETIRED' and rejected.json()['submitted'] is False
    with store.db.transaction(write=False) as tx:
        assert tx.execute('SELECT COUNT(*) AS n FROM xj2_command').fetchone()['n'] == 0
    with pytest.raises(SubmitRejected) as error:
        Inquiry._require_route({'transport': 'mail'})
    assert error.value.code == 'TRANSPORT_RETIRED'


def test_queued_command_under_a_legacy_mail_binding_is_not_dispatched(desk):
    app, client, _flows, transport, _clock = desk
    store = app.state.repository
    confirm(client, draft(client))
    set_transport(store, 'mail')
    with store.db.transaction(write=False) as tx:
        row = dict(tx.execute("SELECT * FROM xj2_command WHERE state='QUEUED'").fetchone())
    app.state.dispatcher.run_once()
    assert not transport.sent
    with pytest.raises(InvalidFact, match='TRANSPORT_RETIRED'):
        app.state.dispatcher._wire(DESK_OWNER, row)
    with store.db.transaction(write=False) as tx:
        assert tx.execute('SELECT state FROM xj2_command WHERE command_id=?', (row['command_id'],)).fetchone()['state'] == 'QUEUED'
    set_transport(store, 'oss')
    app.state.dispatcher.run_once()
    assert [command['transport'] for command in transport.sent] == ['oss']


# Streamed market export and select-all ---------------------------------------------------------

def market_rows(count):
    return [{'code': f'{i:06d}.IB', 'name': f'测试债{i}', 'ib': None, 'io': '2.1' if i % 2 else None,
             'ibv': i, 'iov': 1.5, 'obs': {'broker': ['甲', i]}, 'obv': 'x' * (i % 7), 'ob': '1.0',
             'oo': None, 'oov': 0, 'oos': '', 'val_yield': '2.0' + str(i % 10)} for i in range(count)]


@pytest.fixture
def market_client():
    rows = market_rows(1203)
    payload = {'ok': True, 'data': rows, 'total': len(rows), 'privateCombined': False, 'quoteConfigRevision': '版本-1'}
    market = SimpleNamespace(rows=lambda owner, spec: rows, resolve_page=lambda owner, selection: payload)
    app = FastAPI()

    @app.middleware('http')
    async def user(request, call_next):
        request.state.user = SimpleNamespace(user_id='owner', display_name='QA')
        return await call_next(request)
    app.include_router(router(SimpleNamespace(store=None, commands_core=None), market, None, None))
    with TestClient(app) as client:
        yield client, rows, payload


def test_select_all_streams_the_same_json_bytes(market_client):
    client, _rows, payload = market_client
    response = client.post('/api/bonds/resolve', json={'selection': {'selectAll': True}})
    assert response.status_code == 200 and response.headers['content-type'] == 'application/json'
    assert response.content == JSONResponse(payload).body


def test_bond_export_streams_one_workbook_with_its_exact_length(market_client):
    client, rows, _payload = market_client
    response = client.get('/api/bonds/export')
    assert response.status_code == 200
    assert response.headers['content-disposition'] == 'attachment; filename="xunjia.xlsx"'
    assert int(response.headers['content-length']) == len(response.content)
    book = load_workbook(io.BytesIO(response.content), read_only=True)
    try:
        values = list(book['询价'].iter_rows(values_only=True))
    finally:
        book.close()
    assert values[0][:3] == ('代码', '债券', '内部bid vol（万）') and len(values) == len(rows) + 1
    assert values[1203][0] == rows[1202]['code'] and values[2][6] == json.dumps({'broker': ['甲', 1]}, ensure_ascii=False, separators=(',', ':'))


def test_chat_export_closes_its_read_cursor_before_answering(desk, monkeypatch):
    from server import db as db_module
    app, client, *_ = desk
    closed = []
    real = db_module.stream_rows

    def tracked(*args, **kwargs):
        try:
            yield from real(*args, **kwargs)
        finally:
            closed.append(True)
    monkeypatch.setattr(db_module, 'stream_rows', tracked)
    response = client.get('/api/monitor/export', params={'scope': 'all', 'start': '2026-10-17', 'end': '2026-10-17'})
    assert response.status_code == 200 and closed == [True]


# Test-only read helpers -----------------------------------------------------------------------

def test_group_and_basis_reads_live_only_in_test_support(tmp_path):
    assert not hasattr(Store, 'group') and not hasattr(Commands, 'basis')
    world = World(tmp_path / 'support.sqlite')
    group, member, _thread = world.make()
    row = store_group(world.store, world.owner, group)
    assert row['group_id'] == group and row['summary']['target_volume_wan'] == '2000'
    basis = command_basis(world.commands, world.owner, member, depends_on_group_volume=True)
    assert basis['member_id'] == member and basis['group_volume_version'] == row['version']
    with pytest.raises(InvalidFact):
        command_basis(world.commands, world.owner, member, depends_on_group_volume=1)
