"""Golden equivalence for the third 2026-11-30 review wave (relay/server long functions).

The fixture was produced by the code before the functions were split. Validator
inputs are calls recorded from the regression suites (service and collector)
plus synthetic variants reaching every rejection branch; outcomes are return
values or the exception type and message. ``InstitutionDirectory.put`` replays
recorded snapshots through sequences against a fresh directory and compares the
stored rows. ``UpgradeControl.status`` replays generated ledgers.
"""
from __future__ import annotations

import base64
from contextlib import ExitStack
import fcntl
from functools import cache
import json
import lzma
import math
import os
from pathlib import Path

import pytest

from relay import protocol, wechat_capture
from relay.gateway_paths import InstitutionKeys
from relay.institution_directory import InstitutionDirectory
from server import qt_credentials
from server.upgrade_control import UpgradeControl

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / 'tests/fixtures/relay_server_wave3_golden_20261130.json.xz'
VALIDATORS = {'validate_session_reset': protocol.validate_session_reset,
              'validate_payload': wechat_capture.validate_payload,
              '_event': wechat_capture._event,
              'qt_validate': qt_credentials.validate}


@cache
def golden():
    return json.loads(lzma.decompress(GOLDEN.read_bytes()))


def canonical(value):
    """Dict key order is not part of the public contract; normalize for comparison."""
    if isinstance(value, list):
        return [canonical(v) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {'__dict__'}:
        items = [[canonical(k), canonical(v)] for k, v in value['__dict__']]
        return {'__dict__': sorted(items, key=lambda item: json.dumps(item[0], ensure_ascii=False, sort_keys=True))}
    return {k: canonical(v) for k, v in value.items()}


def encode(value):
    if value is None or type(value) in (bool, int, str):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else {'__float__': repr(value)}
    if type(value) is list:
        return [encode(v) for v in value]
    if type(value) is tuple:
        return {'__tuple__': [encode(v) for v in value]}
    if type(value) is dict:
        return {'__dict__': [[encode(k), encode(v)] for k, v in value.items()]}
    if type(value) in (set, frozenset):
        return {'__set__' if type(value) is set else '__frozenset__': [encode(v) for v in value]}
    if type(value) is bytes:
        return {'__bytes__': base64.b64encode(value).decode()}
    if type(value) is protocol.Binding:
        return {'__binding__': [value.owner_user_id, value.account_uid, value.workbench_id, value.channel]}
    if type(value) is wechat_capture.CaptureGrant:
        return {'__grant__': encode(value.as_dict())}
    raise TypeError(type(value).__name__)


def decode(value):
    if isinstance(value, list):
        return [decode(v) for v in value]
    if not isinstance(value, dict):
        return value
    (tag, item), = value.items()
    if tag == '__float__':
        return float(item)
    if tag == '__tuple__':
        return tuple(decode(v) for v in item)
    if tag == '__dict__':
        return {decode(k): decode(v) for k, v in item}
    if tag == '__set__':
        return {decode(v) for v in item}
    if tag == '__frozenset__':
        return frozenset(decode(v) for v in item)
    if tag == '__bytes__':
        return base64.b64decode(item)
    if tag == '__binding__':
        owner, account, workbench, channel = item
        return protocol.Binding(owner, account, workbench, b'k' * 32, b's' * 32, channel=channel)
    if tag == '__grant__':
        return wechat_capture.CaptureGrant(**decode(item))
    raise ValueError(tag)


def outcome(fn, kwargs):
    try:
        result = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001 - the golden records every outcome
        return {'error': [type(exc).__module__ + '.' + type(exc).__qualname__, str(exc)]}
    return {'result': encode(result)}


def run_put(spec, root):
    keys = InstitutionKeys('i' * 32, spec['owner'], b'k' * 32, b's' * 32)
    directory = InstitutionDirectory(root / 'directory.db', keys, clock=lambda: spec['now'])
    steps = [outcome(directory.put, {'data': data}) for data in decode(spec['steps'])]
    with directory.db() as db:
        snapshot = [list(row) for row in db.execute(
            'SELECT kind,workbench,account,revision,stamp,body,fingerprint FROM ip_snapshot ORDER BY kind,workbench,account')]
        errors = [list(row) for row in db.execute('SELECT kind,code,at FROM ip_directory_error ORDER BY kind')]
    return {'steps': steps, 'snapshot': snapshot, 'errors': errors}


def _configured(spec):
    def configured():
        if spec['operators'] is None:
            raise ValueError('UPGRADE_CHANNEL_UNAVAILABLE')
        return {'operators': spec['operators']}
    return configured


def run_status(spec, root):
    control = UpgradeControl.__new__(UpgradeControl)
    control.app = root / 'app0'
    control.prefix = root / 'prefix' if spec['prefix'] else None
    control.configured = _configured(spec)
    control._blockers = lambda: json.loads(json.dumps(spec['blockers']))
    version = (control.prefix / 'app' if control.prefix else control.app) / 'VERSION.json'
    version.parent.mkdir(parents=True)
    if spec['version'] == 'directory':
        version.mkdir()
    elif spec['version'] is not None:
        version.write_text(spec['version'])
    with ExitStack() as stack:
        if control.prefix:
            if spec['installed']:
                (control.prefix / 'control').mkdir()
                (control.prefix / 'control/installed.json').write_text('{}')
            store = control.store()
            with store.db() as db:
                for job in spec['jobs']:
                    db.execute('INSERT INTO job(id,state,owner,created_at,updated_at,target_build,code,package_sha256,result)'
                               ' VALUES(?,?,?,?,?,?,?,?,?)', [job[key] for key in (
                                   'id', 'state', 'owner', 'created_at', 'updated_at', 'target_build', 'code',
                                   'package_sha256', 'result')])
                for key, value in spec['settings'].items():
                    db.execute('INSERT INTO setting VALUES(?,?)', (key, json.dumps(value)))
            if spec['locked']:
                fd = os.open(store.root / 'operation.lock', os.O_CREAT | os.O_RDWR, 0o600)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
        return outcome(control.status, {'owner': spec['owner']})


@pytest.mark.parametrize('name', sorted(VALIDATORS))
def test_split_validator_matches_pre_refactor_golden(name):
    entries = golden()[name]
    assert len(entries) > 500
    assert [index for index, (args, expected) in enumerate(entries)
            if canonical(outcome(VALIDATORS[name], decode(args))) != canonical(expected)] == []


def test_directory_put_sequences_match_pre_refactor_golden(tmp_path):
    entries = golden()['put']
    assert len(entries) > 200
    assert [index for index, (spec, expected) in enumerate(entries)
            if canonical(run_put(spec, tmp_path / str(index))) != canonical(expected)] == []


def current_status_golden(entries):
    """只变更已核准的诊断权限、投递证据和任务状态，保留原黄金数据。"""
    prepared, messages, pending_messages = [], {}, []
    for spec, original in entries:
        status = decode(original['result']) if 'result' in original else None
        prepared.append((spec, original, status))
        if status is None:
            continue
        # The frozen response recorded the former official hour; preserve every other schedule field.
        if 'schedule' in status:
            assert status['schedule']['time'] == '00:00' and status['schedule']['timezone'] == 'Asia/Shanghai'
            status['schedule']['time'] = '19:00'
        job = status['job']
        observer = status['can_operate']
        status['can_read_diagnostics'] = False
        if not job:
            continue
        saved = next(item for item in spec['jobs'] if item['id'] == job['id'])
        status['can_read_diagnostics'] = observer or (
            status.get('config_error') == 'UPGRADE_CHANNEL_UNAVAILABLE' and saved['owner'] == spec['owner'])
        settings = spec['settings']
        if 'log_delivery:' + job['id'] in settings:
            status['log_delivery'] = {'state': 'unknown', 'code': 'PREVIOUS_LOG_CONTENT_UNCONFIRMED'}

        # 任务状态直接来自台账。恢复中的专用提示仍沿用原断言。
        manual = settings.get('recovery:' + job['id'], {}).get('manual_request', {})
        key = (saved['state'], saved['code'], observer)
        if job['state'] == saved['state']:
            if manual.get('state') not in ('pending', 'running'):
                assert messages.setdefault(key, job['message']) == job['message']
            continue
        assert job['state'] == 'unknown' and saved['state'] in ('queued', 'downloading', 'verifying', 'installing')
        job['state'] = saved['state']
        if manual.get('state') not in ('pending', 'running'):
            pending_messages.append((job, key))

    # 同一台账状态、原因和查看权限的文案，由原黄金样本互相作证。
    for job, key in pending_messages:
        job['message'] = messages[key]
    return [(spec, {'result': encode(status)} if status is not None else original)
            for spec, original, status in prepared]


def test_upgrade_status_matches_reviewed_current_contract(tmp_path):
    entries = current_status_golden(golden()['status'])
    assert len(entries) > 1000
    assert [index for index, (spec, expected) in enumerate(entries)
            if canonical(run_status(spec, tmp_path / str(index))) != canonical(expected)] == []
