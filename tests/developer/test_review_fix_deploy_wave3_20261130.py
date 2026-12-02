"""Behaviour-preserving refactor gates: golden observations recorded before the split.

Each observer replays one refactored function on synthetic fixtures and reduces the
result to a deterministic view (paths, timestamps and random ids removed). The
expected digests were recorded with the pre-refactor implementation.
"""
from __future__ import annotations

from tests.release.collector_bundle_support import stage_collector_patch
import base64
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import sys
import tarfile
import threading
import time
import uuid
import zipfile

import pytest

from deploy import build_incremental as builder
from deploy import build_offline
from deploy import install_jump_maintenance as jump
from deploy.frontend_build import source_hash
from scripts import process_runner
import control_contract
import install_upgrade_control
import relay.upgrade_package  # noqa: F401  (cached before render_package prepends a synthetic ROOT)
import scripts.build_collector_runtime as collector_runtime
import scripts.export_oceanbase_schema as export_schema

ROOT = Path(__file__).resolve().parents[2]
FIXED = (2026, 1, 1, 0, 0, 0)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def scrub(value, tmp):
    return json.loads(json.dumps(value, default=str).replace(str(tmp), '<tmp>'))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


def make_zip(path, members):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members.items():
            archive.writestr(zipfile.ZipInfo(name, FIXED), data)
    return path


def failure(exc, tmp):
    return scrub([type(exc).__name__, *[str(arg) for arg in exc.args]], tmp)


# ---------------------------------------------------------------- process_runner

RUNNER_CASES = ('pass', 'fail', 'missing_marker', 'artifact_missing', 'artifact_present', 'timeout',
                'timeout_diagnostic_fails', 'empty_command', 'non_string_argument', 'bad_cwd', 'bad_timeout',
                'bad_mode', 'existing_log', 'source_drift', 'pytest_collect', 'pytest_run', 'pytest_run_failure',
                'pytest_inventory_mismatch', 'cancelled')


def runner_case(tmp, name):
    py = sys.executable
    options = dict(cwd=tmp, log_path=tmp / 'logs/command.log', timeout=20, term_grace=.2, kill_grace=.5,
                   diagnostic_timeout=5, diagnostic_command=[py, '-c', 'pass'])
    command = [py, '-c', 'print("done")']
    (tmp / 'logs').mkdir()
    write(tmp / 'test_tiny.py', 'def test_a():\n    assert True\n\ndef test_b():\n    assert True\n')
    write(tmp / 'test_failing.py', 'def test_a():\n    assert False\n')
    pytest_command = [py, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'test_tiny.py']
    if name == 'pass':
        options['expected_markers'] = ('done',)
    elif name == 'fail':
        command = [py, '-c', 'raise SystemExit(3)']
    elif name == 'missing_marker':
        options['expected_markers'] = ('absent',)
    elif name == 'artifact_missing':
        options['expected_artifacts'] = ('out.txt',)
    elif name == 'artifact_present':
        command = [py, '-c', 'open("out.txt","w").write("artifact")']
        options['expected_artifacts'] = ('out.txt', str(tmp / 'out.txt'))
    elif name in ('timeout', 'timeout_diagnostic_fails', 'cancelled'):
        command = [py, '-c', 'import time; time.sleep(30)']
        options['timeout'] = 15 if name == 'cancelled' else .6
        if name == 'timeout_diagnostic_fails':
            options['diagnostic_command'] = [py, '-c', 'raise SystemExit(1)']
    elif name == 'empty_command':
        command = []
    elif name == 'non_string_argument':
        command = [py, 1]
    elif name == 'bad_cwd':
        options['cwd'] = tmp / 'absent'
    elif name == 'bad_timeout':
        options['timeout'] = 0
    elif name == 'bad_mode':
        options['pytest_mode'] = 'other'
    elif name == 'existing_log':
        write(tmp / 'logs/command.log', 'occupied\n')
    elif name == 'source_drift':
        write(tmp / 'drift.py', 'open(__file__, "a").write("# changed\\n")\n')
        command = [py, 'drift.py']
    elif name.startswith('pytest_'):
        command = pytest_command
        options['pytest_mode'] = 'collect' if name == 'pytest_collect' else 'run'
        options['expected_nodeids'] = ['test_tiny.py::test_a', 'test_tiny.py::test_b']
        if name == 'pytest_run_failure':
            command = pytest_command[:-1] + ['test_failing.py']
            options['expected_nodeids'] = ['test_failing.py::test_a']
        elif name == 'pytest_inventory_mismatch':
            options['expected_nodeids'] = ['test_tiny.py::test_a']
    return command, options


def cancel_after_begin(progress):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if any(event['event'] == 'BEGIN' for event in json.loads(progress.read_text())['events']):
                time.sleep(.2)
                os.kill(os.getpid(), signal.SIGTERM)
                return
        except (OSError, ValueError):
            pass
        time.sleep(.01)


def observe_runner(tmp, name):
    command, options = runner_case(tmp, name)
    watcher = None
    if name == 'cancelled':
        watcher = threading.Thread(target=cancel_after_begin, args=(tmp / 'logs/progress.json',))
        watcher.start()
    try:
        result = process_runner.run_command(command, **options)
    finally:
        if watcher is not None:
            watcher.join()
    evidence = {key: Path(value) for key, value in result['evidence'].items()}
    events = json.loads(evidence['events'].read_text())['events'] if evidence['events'].is_file() else None
    manifest = json.loads(evidence['manifest'].read_text()) if evidence['manifest'].is_file() else None
    verified = None
    if evidence['result'].name == 'result.json':
        try:
            verified = process_runner.verify_evidence(evidence['result'])['status']
        except (OSError, ValueError, KeyError) as exc:
            verified = type(exc).__name__
    return scrub({
        'status': result['status'], 'exit_code': result['exit_code'], 'passed': result['passed'],
        'timed_out': result['timed_out'], 'cancelled': result['cancelled'],
        'process_exit_code': result['process_exit_code'], 'keys': sorted(result),
        'errors': [[e['stage'], e['type'], e['message']] for e in result['errors']],
        'cleanup_complete': result['cleanup']['complete'], 'source_drift': len(result['source_drift']),
        'executed_tail': result.get('executed_command', [])[-3:],
        'diagnostic_error': (result.get('diagnostic') or {}).get('error'),
        'pytest': sorted((result.get('pytest') or {}).get('nodeids', [])),
        'events': None if events is None else [e['event'] for e in events],
        'manifest_files': None if manifest is None else len(manifest['files']),
        'source_inputs': None if manifest is None else len(manifest['source_inputs']),
        'artifacts': None if manifest is None else len(manifest['output_artifacts']),
        'result_file': evidence['result'].name, 'verified': verified,
        'log_exists': evidence['log'].is_file(),
    }, tmp)


# ------------------------------------------------------- build_offline.collector_files

COLLECTOR_CASES = ('current_ok', 'current_with_data_member', 'legacy_ok', 'legacy_require_current',
                   'legacy_metadata_current', 'legacy_marker_current', 'wheel_missing', 'wheel_symlink',
                   'manifest_missing', 'manifest_symlink', 'wheel_name_mismatch', 'manifest_without_wheel_name',
                   'sha_mismatch', 'hashes_not_dict', 'marker_syntax', 'marker_value_error',
                   'marker_hash_mismatch', 'metadata_marker_mismatch', 'metadata_other_name',
                   'current_set_mismatch', 'members_mismatch', 'current_without_marker', 'escaping_hash',
                   'source_drift', 'source_symlink', 'payload_drift', 'bad_zip')
COLLECTOR_FILES = ('relay/b.py', 'server/a.py')


def collector_case(tmp, name):
    root = tmp / 'root'
    sources = {'server/a.py': b'A = 1\n', 'relay/b.py': b'B = 2\n'}
    legacy = name.startswith('legacy') or name == 'escaping_hash'
    if legacy:
        sources.pop('relay/b.py')
    for rel, data in sources.items():
        write(root / rel, data)
    hashes = {rel: hashlib.sha256(data).hexdigest() for rel, data in sources.items()}
    members = dict(sources)
    marker_hashes = dict(hashes)
    version, meta_version, meta_name = '9.9.9', '9.9.9', 'xunjia-collector-runtime'
    with_marker = not legacy and name != 'current_without_marker'
    with_metadata = not legacy
    kwargs = {}
    wheel_name = ('legacy_runtime-1.0-py3-none-any.whl' if legacy
                  else 'xunjia_collector_runtime-9.9.9-py3-none-any.whl')
    if name == 'current_with_data_member':
        members['server/data.txt'] = b'not python'
    elif name == 'legacy_require_current':
        kwargs['require_current'] = True
    elif name == 'legacy_metadata_current':
        with_metadata = True
    elif name == 'legacy_marker_current':
        with_marker = True
    elif name == 'marker_hash_mismatch':
        marker_hashes['server/a.py'] = '0' * 64
    elif name == 'metadata_marker_mismatch':
        meta_version = '9.9.8'
    elif name == 'metadata_other_name':
        meta_name, meta_version = 'other-distribution', '1.0'
    elif name == 'current_set_mismatch':
        hashes.pop('relay/b.py')
        members.pop('relay/b.py')
        marker_hashes = dict(hashes)
    elif name == 'members_mismatch':
        members['relay/c.py'] = b'C = 3\n'
    elif name == 'escaping_hash':
        members['server/../x.py'] = b'X = 1\n'
        hashes['server/../x.py'] = hashlib.sha256(b'X = 1\n').hexdigest()
    elif name == 'payload_drift':
        members['server/a.py'] = b'A = 2\n'
    archive = dict(members)
    if with_marker:
        archive['server/_collector_build.py'] = ('VERSION = %r\nSOURCE_HASHES = %r\n' % (version, marker_hashes)).encode()
        if name == 'marker_syntax':
            archive['server/_collector_build.py'] = b'VERSION = (\n'
        elif name == 'marker_value_error':
            archive['server/_collector_build.py'] = b'VERSION = compute()\n'
    if with_metadata:
        archive['xunjia_collector_runtime-9.9.9.dist-info/METADATA'] = (
            'Metadata-Version: 2.1\nName: %s\nVersion: %s\n' % (meta_name, meta_version)).encode()
    wheel = make_zip(tmp / 'dist' / wheel_name, archive)
    if name == 'bad_zip':
        wheel.write_bytes(b'not a zip archive')
    evidence = {'wheel': wheel.name, 'sha256': hashlib.sha256(wheel.read_bytes()).hexdigest(), 'source_hashes': hashes}
    if name == 'wheel_name_mismatch':
        evidence['wheel'] = 'other.whl'
    elif name == 'manifest_without_wheel_name':
        evidence.pop('wheel')
    elif name == 'sha_mismatch':
        evidence['sha256'] = '0' * 64
    elif name == 'hashes_not_dict':
        evidence['source_hashes'] = list(hashes)
    manifest = write(wheel.with_name('collector-runtime-manifest.json'), json.dumps(evidence))
    if name == 'wheel_missing':
        wheel.unlink()
    elif name == 'wheel_symlink':
        real = wheel.rename(tmp / 'real.whl')
        wheel.symlink_to(real)
    elif name == 'manifest_missing':
        manifest.unlink()
    elif name == 'manifest_symlink':
        real = manifest.rename(tmp / 'real-manifest.json')
        manifest.symlink_to(real)
    elif name == 'source_drift':
        write(root / 'server/a.py', 'A = 99\n')
    elif name == 'source_symlink':
        real = (root / 'server/a.py').rename(tmp / 'a.py')
        (root / 'server/a.py').symlink_to(real)
    return root, wheel, kwargs


def observe_collector(tmp, name, monkeypatch):
    monkeypatch.setattr(collector_runtime, 'FILES', COLLECTOR_FILES)
    monkeypatch.setattr(collector_runtime, 'VERSION', '9.9.9')
    root, wheel, kwargs = collector_case(tmp, name)
    try:
        result = build_offline.collector_files(root, wheel)
    except Exception as exc:
        return failure(exc, tmp)
    return ['ok', sorted(result), sorted(scrub([str(path) for path in result.values()], tmp))]


# ------------------------------------------------------- build_offline.render_package

RENDER_CASES = ('full', 'full_arm_rollback', 'minimal', 'minimal_bootstrap', 'signed', 'output_exists',
                'frontend_missing', 'sql_drift', 'template_secret', 'wheelhouse_missing', 'pip_ambiguous',
                'arm_missing', 'input_symlink', 'dirty_payload', 'incomplete_exists', 'collector_missing')


def render_inputs(tmp, name, monkeypatch):
    root = tmp / 'source'
    stage_collector_patch(root)
    write(root/"tests/cutover/fixtures/media_218/manifest.json", "{}")
    write(root/"tests/cutover/fixtures/media_218/ledger.sql", "-- fixture media ledger")
    write(root/"tests/cutover/fixtures/media_218/generate.py", "# fixture media generator")
    for rel in ('server/__init__.py', 'relay/__init__.py', 'collector/__init__.py', 'collector/managed_session.py',
                'collector/qb_login.py','collector/qb_gateway.py', 'collector/qb_sign.py', 'collector/qb_ws.py', 'collector/qb_apollo.py',
                'collector/pb_raw.py', 'collector/store.py', 'collector/schema.sql', 'deploy/manager.py',
                'deploy/runtime_check.py', 'deploy/package_tests.py', 'deploy/README.md',
                'deploy/collector-qtrade-v22/source/tests/acceptance/test_example.py', 'scripts/tool.py',
                'tests/conftest.py', 'tests/institution_test_support.py', 'tests/tls_material.py',
                'tests/release/test_example.py', 'tests/cutover/test_cutover.py',
                'tests/acceptance/test_oceanbase_schema_sql_20261015.py',
                'tests/acceptance/test_public_market_tools_20261016.py', 'tests/negotiation_support.py','tests/market_source_support.py','tests/model_wire_support.py', 'tests/acceptance/test_qtrade_native_port_20261014.py', 'tests/cutover/fixtures/bp_three_bonds_recorded.json'):
        write(root / rel, '# synthetic %s\n' % rel)
    for rel in ('deploy/06-check-runtime.sh', 'deploy/05-test-package.sh', 'deploy/01-install.sh'):
        write(root / rel, '#!/bin/sh\nexit 0\n')
    template = ("XUNJIA_DATABASE_URL='mysql+pymysql://u:REPLACE_DATABASE_PASSWORD@h:2881/xunjia_business'\n"
                "XUNJIA_RUN_BACKGROUND='1'\nXUNJIA_PORT='8000'\n")
    if name == 'template_secret':
        template += "XUNJIA_SSO_SECRET='synthetic-not-a-secret'\n"
    write(root / 'config/xunjia.env.example', template)
    write(root / 'config/xunjia.env', 'PRIVATE_SITE_CANARY=never-ship\n')
    write(root / 'config/README.md', 'Synthetic configuration\n')
    write(root / 'config/institution-connection.example.json', '{}\n')
    write(root / 'config/institution-auth.example.yaml', 'key: REPLACE_INSTITUTION_KEY\nsm4_key: REPLACE_16_BYTES\n')
    write(root / 'config/bond-dictionary.file.example.json', '{"source": "file"}\n')
    write(root / 'requirements.lock', 'pymysql==1.2.3\ncffi==2.1.1\n')
    write(root / 'requirements-dev.lock', 'pytest==9.1.1\n')
    sql = write(root / 'sql/oceanbase/001_xunjia_schema_mysql.sql', '-- synthetic SQL\n')
    write(root / 'dify/negotiation_v22/analysis.yml', 'app: synthetic\n')
    write(root / 'web/index.html', '<html>synthetic source</html>\n')
    dist = {'index.html': b'<html>synthetic output</html>\n', 'assets/app.js': b'console.log(1)\n'}
    if name == 'dirty_payload':
        dist['assets/debug.log'] = b'synthetic log\n'
    if name != 'frontend_missing':
        for rel, data in dist.items():
            write(root / 'web/dist' / rel, data)
        write(root / 'web/dist/assets/build-version.json', json.dumps({
            'version': 'wave3-synthetic', 'source_hash': source_hash(root / 'web'),
            'assets': {rel: hashlib.sha256(data).hexdigest() for rel, data in dist.items()}}))
    if name == 'input_symlink':
        (root / 'deploy/linked.py').symlink_to(root / 'deploy/manager.py')
    wheels = tmp / 'wheels'

    def wheel(arch, dist_name, version, tag='py3-none-any'):
        stem = dist_name.replace('-', '_')
        make_zip(wheels / arch / f'{stem}-{version}-{tag}.whl', {
            f'{stem}-{version}.dist-info/METADATA': f'Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n'})

    wheel('aarch64', 'pymysql', '1.2.3')
    wheel('aarch64', 'cffi', '2.1.1', 'cp312-cp312-manylinux_2_17_aarch64')
    wheel('aarch64', 'pytest', '9.1.1')
    if name != 'wheelhouse_missing':
        wheel('x86_64', 'cffi', '2.1.1', 'cp312-cp312-manylinux_2_17_x86_64')
    for dist_name, version in (('pip', '25.2'), ('setuptools', '80.9.0'), ('wheel', '0.45.1')):
        wheel('common', dist_name, version)
    if name == 'pip_ambiguous':
        wheel('common', 'pip', '25.3')
    runtime = write(tmp / 'python-runtime-aarch64.tar.gz', 'synthetic runtime\n')
    collector = make_zip(tmp / 'collector/xunjia_collector_runtime-9.9.9-py3-none-any.whl', {
        'server/__init__.py': (root / 'server/__init__.py').read_bytes(),
        'relay/__init__.py': (root / 'relay/__init__.py').read_bytes(),
        'server/_collector_build.py': ("VERSION = '9.9.9'\nSOURCE_HASHES = %r\n" % {
            rel: hashlib.sha256((root / rel).read_bytes()).hexdigest()
            for rel in ('server/__init__.py', 'relay/__init__.py')}).encode(),
        "xunjia_collector_runtime-9.9.9.dist-info/METADATA": b"Metadata-Version: 2.1\nName: xunjia-collector-runtime\nVersion: 9.9.9\n"})
    write(collector.with_name('collector-runtime-manifest.json'), json.dumps({
        'wheel': collector.name, 'sha256': hashlib.sha256(collector.read_bytes()).hexdigest(),
        'source_hashes': {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest()
                          for rel in ('server/__init__.py', 'relay/__init__.py')}}))
    tools = tmp / 'tools'
    write(tools / 'busybox', 'synthetic busybox\n')
    write(tools / 'LICENSE.GPL-2.0', 'synthetic license\n')
    monkeypatch.setattr(build_offline, 'ROOT', root)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setattr(collector_runtime, 'FILES', ('relay/__init__.py', 'server/__init__.py'))
    monkeypatch.setattr(collector_runtime, 'VERSION', '9.9.9')
    monkeypatch.setattr(export_schema, 'SQL_FILE', sql)
    monkeypatch.setattr(export_schema, 'render', lambda: '-- synthetic SQL\n' if name != 'sql_drift' else '-- other\n')
    real_validator = build_offline.validate_arm_runtime
    monkeypatch.setattr(build_offline, 'validate_arm_runtime',
                        lambda path: None if path == runtime else real_validator(path))
    monkeypatch.setattr(build_offline, 'bootstrap_tool_files', lambda directory: {
        'runtime/tools/busybox-aarch64': directory / 'busybox',
        'third-party/busybox-static/LICENSE.GPL-2.0': directory / 'LICENSE.GPL-2.0'})
    original = build_offline.subprocess.check_output
    monkeypatch.setattr(build_offline.subprocess, 'check_output', lambda command, **kw: (
        '1' * 40 + '\n' if command == ['git', 'rev-parse', 'HEAD'] else original(command, **kw)))
    output = tmp / 'out/package.tar.gz'
    kwargs = dict(collector_wheel=collector)
    if name in ('full_arm_rollback', 'minimal', 'minimal_bootstrap', 'pip_ambiguous'):
        kwargs['arm_runtime'] = runtime
    if name == 'full_arm_rollback':
        kwargs['rollback_compatible_builds'] = ['build-b', 'build-a', 'build-b']
    if name in ('minimal', 'minimal_bootstrap', 'pip_ambiguous'):
        kwargs['minimal_aarch64'] = True
    if name == 'minimal_bootstrap':
        kwargs['bootstrap_tools'] = tools
    if name == 'arm_missing':
        kwargs['arm_runtime'] = tmp / 'absent-runtime.tar.gz'
    if name == 'collector_missing':
        kwargs['collector_wheel'] = None
    if name == 'signed':
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        kwargs['signing_key'] = write(tmp / 'signing.pem', Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    if name == 'output_exists':
        write(output, 'existing\n')
    if name == 'incomplete_exists':
        write(output.with_name(output.name + '.incomplete'), 'partial\n')
    return output, tmp / 'wheels', kwargs


def tar_view(path):
    members = []
    with tarfile.open(path) as archive:
        for info in archive.getmembers():
            name = '/'.join(Path(info.name).parts[1:])
            row = {'name': name, 'type': info.type.decode(), 'uid': info.uid, 'gid': info.gid,
                   'uname': info.uname, 'gname': info.gname, 'mtime': info.mtime}
            if info.isfile():
                data = archive.extractfile(info).read()
                row['mode'] = oct(info.mode)
                if name == 'VERSION.json':
                    version = json.loads(data)
                    assert version.pop('created_utc')
                    row['content'] = version
                elif name == 'SHA256SUMS.txt':
                    row['content'] = [line if not line.endswith('  VERSION.json') else 'VERSION.json'
                                      for line in data.decode().splitlines()]
                elif name == 'config/RELEASE-SIGNATURE.json':
                    row['content'] = sorted(json.loads(data))
                else:
                    row['sha256'] = hashlib.sha256(data).hexdigest()
            members.append(row)
    return members


def observe_render(tmp, name, monkeypatch):
    output, wheels, kwargs = render_inputs(tmp, name, monkeypatch)
    stream = io.StringIO()
    try:
        with contextlib.redirect_stdout(stream):
            build_offline.render_package(output, wheels, **kwargs)
    except Exception as exc:
        return {'error': failure(exc, tmp), 'out': sorted(p.name for p in output.parent.iterdir())
                if output.parent.is_dir() else None}
    printed = json.loads(stream.getvalue())
    assert printed.pop('archive') == str(output)
    assert printed.pop('sha256') == hashlib.sha256(output.read_bytes()).hexdigest()
    assert printed.pop('bytes') == output.stat().st_size
    assert output.with_name(output.name + '.sha256').read_text() == printed_sha(output)
    return {'printed': printed, 'members': tar_view(output), 'out': sorted(p.name for p in output.parent.iterdir())}


def printed_sha(output):
    return hashlib.sha256(output.read_bytes()).hexdigest() + '  ' + output.name + '\n'


# ------------------------------------------------------- build_incremental.build

BUILD_CASES = ('basic', 'signature', 'stale_signature', 'release_sequence', 'invalid_sequence', 'boolean_sequence',
               'qa_history', 'qa_history_incomplete', 'quote_index', 'physical_index', 'review_schema',
               'optional_reply', 'automatic_reply', 'automatic_reply_incomplete', 'schema_rejected',
               'control', 'control_incomplete', 'control_rejected', 'output_exists', 'no_baseline',
               'site_config')


def sample(root, build, code, extra=None):
    write(root / 'app/server/schema.py', 'SCHEMA = "unchanged"\n')
    write(root / 'sql/oceanbase/001_xunjia_schema_mysql.sql', '-- unchanged schema\n')
    write(root / 'app/server/app.py', code)
    write(root / 'config/xunjia.env.example', 'EXAMPLE_ONLY=1\n')
    write(root / 'config/xunjia.env', 'SITE_SECRET=synthetic_private_never_ship\n')
    write(root / 'runtime/python-runtime-aarch64.tar.gz', b'synthetic_unchanged_runtime' * 400)
    write(root / 'deploy/start.sh', '#!/bin/sh\nexit 0\n')
    for rel in ('requirements.lock','deploy/control_bootstrap.py','deploy/common.py','deploy/mount_bootstrap.py','deploy/install_upgrade_control.py','deploy/upgrade_daemon.py','deploy/remote_upgrade.py','deploy/upgrade-recovery.html'):
        write(root/rel,(ROOT/rel).read_bytes())
    for rel, data in (extra or {}).items():
        write(root / rel, data)
    seal(root, build)
    return root


def seal(root, build):
    write(root / 'VERSION.json', json.dumps({'build_id': build}))
    rows = [hashlib.sha256(p.read_bytes()).hexdigest() + '  ' + p.relative_to(root).as_posix()
            for p in sorted(root.rglob('*')) if p.is_file()
            and p.relative_to(root).as_posix() not in ('SHA256SUMS.txt', 'config/xunjia.env')]
    write(root / 'SHA256SUMS.txt', '\n'.join(rows) + '\n')


def load(script):
    spec = importlib.util.spec_from_file_location('capsule_' + uuid.uuid4().hex, script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_inputs(tmp, name, monkeypatch):
    extra = {}
    old_extra = {}
    kwargs = {}
    calls = []
    if name.startswith('qa_history'):
        extra['sql/oceanbase/005_qa_history.sql'] = 'CREATE TABLE qa;\n'
        extra['deploy/qa_history_migration.py'] = '# qa\n'
        if name == 'qa_history':
            extra['deploy/database_upgrade.py'] = '# db\n'
            extra['app/server/qa_history.py'] = '# history\n'
    if name == 'quote_index':
        extra.update({'app/collector/migrate_qb_live_indexes.sql': '-- idx\n', 'deploy/physical_thread_migration.py': '#\n',
                      'deploy/database_upgrade.py': '# db\n'})
    if name in ('physical_index', 'review_schema', 'optional_reply', 'automatic_reply', 'automatic_reply_incomplete',
                'schema_rejected'):
        extra['sql/oceanbase/001_xunjia_schema_mysql.sql'] = '-- changed schema\n'
        extra.update({'deploy/physical_thread_migration.py': '#\n', 'app/server/negotiation/schema.py': '#\n',
                      'app/server/db.py': '#\n', 'deploy/database_upgrade.py': '# db\n',
                      'sql/oceanbase/006_thread_physical_index.sql': '-- 006\n',
                      'sql/oceanbase/007_review_indexes_quarantine.sql': '-- 007\n'})
        monkeypatch.setattr(builder, 'compatible_physical_index', lambda s, t: name == 'physical_index')
        monkeypatch.setattr(builder, 'compatible_review_schema', lambda s, t: name == 'review_schema')
        monkeypatch.setattr(builder, 'compatible_reply_column', lambda s, t, o, n: name != 'schema_rejected')
        if name == 'optional_reply':
            kwargs['automatic_reply_migration'] = True
        if name.startswith('automatic_reply'):
            kwargs['automatic_reply_migration'] = True
            if name == 'automatic_reply':
                extra['deploy/incremental_database.py'] = '# migrate\n'
    if name.startswith('control'):
        extra['deploy/install_upgrade_control.py'] = '# control\n'
        if name != 'control_incomplete':
            for rel in ('deploy/upgrade_daemon.py', 'deploy/control_bootstrap.py', 'deploy/upgrade-recovery.html',
                        'deploy/mount_bootstrap.py'):
                extra[rel] = '# %s\n' % rel
        kwargs['authorize_control_bootstrap'] = True

        def check_baseline(source, target, authorize=False):
            calls.append(['check_baseline', Path(source).name, Path(target).name, authorize])
            if name == 'control_rejected':
                raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
            return {'changes': [{'path': 'control/bootstrap.py', 'base': Path(source).name}]}

        def merge_authorization(changes):
            calls.append(['merge_authorization', changes])
            return {'control/bootstrap.py': ['a' * 64, 'b' * 64]}
        monkeypatch.setattr(control_contract, 'check_baseline', check_baseline)
        monkeypatch.setattr(control_contract, 'merge_authorization', merge_authorization)
    if name == 'site_config':
        extra['config/site-secret.json'] = '{}\n'
    if name == 'release_sequence':
        kwargs['release_sequence'] = 7
    if name == 'invalid_sequence':
        kwargs['release_sequence'] = 0
    if name == 'boolean_sequence':
        kwargs['release_sequence'] = True
    old = sample(tmp / 'old', 'base-one', 'old source\n', old_extra)
    other = sample(tmp / 'other', 'base-two', 'other old source\n', old_extra)
    target = sample(tmp / 'new', 'target-release', 'new source\n', extra)
    if name=='control_incomplete':
        (target/'deploy/remote_upgrade.py').unlink()
        seal(target,'b'*64)
    if name in ('signature', 'stale_signature'):
        sums = hashlib.sha256((target / 'SHA256SUMS.txt').read_bytes()).hexdigest()
        write(target / 'config/RELEASE-SIGNATURE.json', json.dumps(
            {'sha256sums_sha256': sums if name == 'signature' else '0' * 64, 'signature': 'synthetic'}))
    output = tmp / 'out/upgrade.py'
    if name == 'output_exists':
        write(output, 'existing\n')
    baselines = [] if name == 'no_baseline' else [old, other]
    return baselines, target, output, kwargs, calls


def observe_build(tmp, name, monkeypatch):
    monkeypatch.setattr(sys, 'path', list(sys.path))
    baselines, target, output, kwargs, calls = build_inputs(tmp, name, monkeypatch)
    try:
        result = builder.build(baselines, target, output, **kwargs)
    except Exception as exc:
        return {'error': failure(exc, tmp), 'calls': calls, 'written': output.is_file() and name != 'output_exists'}
    rendered = output.read_text(encoding='utf8')
    module = load(output)
    template = Path(builder.runtime.__file__).read_text()
    assert rendered == template.replace('CAPSULE = None', 'CAPSULE = ' + repr(module.CAPSULE)).replace(
        'PAYLOAD = {}', 'PAYLOAD = ' + repr(module.PAYLOAD))
    assert result.pop('script') == str(output)
    assert result.pop('sha256') == hashlib.sha256(output.read_bytes()).hexdigest()
    assert result.pop('bytes') == output.stat().st_size
    assert output.with_suffix('.py.sha256').read_text() == printed_sha(output)
    return {'capsule_repr': repr(module.CAPSULE), 'payload_repr': repr(module.PAYLOAD), 'result': result,
            'mode': oct(output.stat().st_mode & 0o777), 'calls': calls,
            'payload': {key: zlib_text(value) for key, value in module.PAYLOAD.items()}}


def zlib_text(value):
    import zlib
    return hashlib.sha256(zlib.decompress(base64.b64decode(value))).hexdigest()


# ------------------------------------------------------- incremental.deploy

DEPLOY_CASES = ('check', 'apply', 'same_build', 'all_migrations', 'automatic_no_ddl', 'same_build_pending',
                'same_build_applied', 'mount_failure', 'service_inactive', 'stop_boundary_missed',
                'metadata_mismatch', 'control', 'control_rejected', 'config_changed_during_upgrade',
                'config_changed_during_check', 'lock_busy', 'qa_only_check', 'unsupported_install',
                'missing_install')
MIGRATIONS = ('automatic_reply_migration', 'automatic_qa_history_migration', 'automatic_physical_index_migration',
              'automatic_review_schema_migration', 'automatic_quote_index_migration')


class Service:
    def __init__(self, log, active):
        self.log, self.running = log, active

    def active(self):
        self.log.append('service.active=' + str(self.running))
        return self.running

    def stop(self):
        self.log.append('service.stop')
        self.running = False

    def start(self):
        self.log.append('service.start')
        self.running = True

    def validate(self):
        self.log.append('service.validate')


class Manager:
    def __init__(self, log, prefix, options):
        self.log, self.prefix, self.options = log, prefix, options
        self.service = Service(log, options.get('active', True))

    def preflight(self):
        self.log.append('preflight')
        return {'integrity': 'verified'}

    def current(self):
        self.log.append('current')
        return self.prefix / 'releases' / 'synthetic-new'

    def validate_release(self, path):
        self.log.append('validate_release:' + path.name)
        return {'build_id': self.options.get('validated', 'base-one')}

    def verify_installed(self, liveness=False):
        self.log.append('verify_installed:' + str(liveness))
        return {'status': 'business_ready'}

    @contextlib.contextmanager
    def lock(self):
        self.log.append('lock')
        yield
        self.log.append('unlock')

    def ensure_idle(self):
        self.log.append('ensure_idle')

    def recover_quote_credentials(self):
        self.log.append('recover_quote_credentials')

    def install(self, on_stopped=None):
        self.log.append('install:' + ('on_stopped' if on_stopped else 'plain'))
        self.service.stop()
        if on_stopped is not None and self.options.get('reach_boundary', True):
            on_stopped()
        if self.options.get('install_hook'):
            self.options['install_hook']()
        self.service.start()
        return {'release_id': 'synthetic-new'}

    def rollback(self):
        self.log.append('rollback')
        return {'status': 'rollback_verified'}


def migration(name, log, statuses, hook=None):
    def run(prefix, apply=False):
        log.append(name + (':apply' if apply else ':check'))
        if hook is not None and not apply:
            hook()
        status = statuses.get(name, 'MIGRATION_REQUIRED') if not apply else 'APPLIED'
        return {'status': status, 'ddl_executed': bool(apply)}
    return run


def deploy_inputs(tmp, name, monkeypatch):
    monkeypatch.setattr(sys, 'path', list(sys.path))
    nginx = {n: (ROOT / 'deploy' / n).read_bytes() for n in ('nginx-xunjia-map.conf', 'nginx-xunjia-locations.conf')}
    extra = {'deploy/' + n: data for n, data in nginx.items()}
    old = sample(tmp / 'old', 'base-one', 'old source\n', extra)
    target = sample(tmp / 'new', 'target-release', 'new source\n', extra)
    out = tmp / 'upgrade.py'
    if name in ('all_migrations', 'automatic_no_ddl', 'stop_boundary_missed'):
        from hashlib import sha256
        import re
        metadata = json.loads((target / 'VERSION.json').read_bytes())
        metadata['rollback_compatible_builds'] = [json.loads((old / 'VERSION.json').read_bytes())['build_id']]
        (target / 'VERSION.json').write_text(json.dumps(metadata))
        sums = target / 'SHA256SUMS.txt'
        digest = sha256((target / 'VERSION.json').read_bytes()).hexdigest()
        lines, matched = re.subn(r'(?m)^[a-f0-9]{64}  VERSION\.json$', digest + '  VERSION.json', sums.read_text())
        assert matched == 1
        sums.write_text(lines)
    builder.build([old], target, out)
    module = load(out)
    bundle = module.materialize(old)
    prefix = tmp / 'installed'
    write(prefix / 'app/server/app.py', '# dedicated app')
    installed_build = 'target-release' if name.startswith('same_build') else 'base-one'
    if name == 'unsupported_install':
        installed_build = 'newer-unreviewed'
    write(prefix / 'app/VERSION.json', json.dumps({'build_id': installed_build}))
    if name != 'missing_install':
        write(prefix / 'config/xunjia.env', 'SITE_SECRET=synthetic_keep_exactly\n').chmod(0o600)
    write(prefix / 'state/journal', 'UNKNOWN must survive')
    config = tmp / 'nginx'
    write(config / 'nginx.conf', f'events {{}}\nhttp {{\n include {config}/conf.d/*.conf;\n}}\n')
    write(config / 'conf.d/njcb.conf', 'server {\n listen 80;\n location /api/ { proxy_pass http://127.0.0.1:8000; }\n}\n')
    import common
    log, statuses, options = [], {}, {}
    flags = ()
    if name in ('all_migrations', 'automatic_no_ddl', 'same_build_pending', 'same_build_applied',
                'stop_boundary_missed', 'metadata_mismatch', 'config_changed_during_check'):
        flags = MIGRATIONS
    if name == 'qa_only_check':
        flags = ('automatic_qa_history_migration',)
    for flag in flags:
        module.CAPSULE[flag] = True
    if flags and name != 'missing_install':
        module.CAPSULE['installed_files'] = {installed_build: common.snapshot_payload(prefix / 'app')}
    if name == 'automatic_no_ddl':
        statuses['database'] = 'ALREADY_APPLIED'
    if name == 'same_build_applied':
        statuses.update({key: 'ALREADY_APPLIED' for key in ('qa_history', 'physical_index', 'review_schema')})
        statuses['quote_index'] = 'NOT_APPLICABLE'
    if name == 'same_build_pending':
        statuses.update({'qa_history': 'ALREADY_APPLIED', 'physical_index': 'ALREADY_APPLIED',
                         'review_schema': 'MIGRATION_REQUIRED', 'quote_index': 'NOT_APPLICABLE'})
    if name.startswith('same_build'):
        options['validated'] = 'target-release'
    if name == 'metadata_mismatch':
        options['validated'] = 'other'
    if name == 'service_inactive':
        options['active'] = False
    if name == 'stop_boundary_missed':
        options['reach_boundary'] = False
    if name == 'config_changed_during_upgrade':
        options['install_hook'] = lambda: write(prefix / 'config/added.json', '{}\n')
    hook = (lambda: write(prefix / 'config/late.json', '{}\n')) if name == 'config_changed_during_check' else None
    if name.startswith('control'):
        module.CAPSULE['independent_upgrade_control'] = True
        module.CAPSULE['control_authorization'] = {'control/bootstrap.py': ['a' * 64, 'b' * 64]}

    def check_installed(bundle_path, prefix_path, installing=False, authorization=None):
        log.append(['control.check_installed', installing, sorted(authorization or {})])
        if name == 'control_rejected':
            raise ValueError('CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED')
        return {'compatible': True}

    def install(bundle_path, prefix_path, config_dir=None, authorization=None):
        log.append(['control.install', Path(config_dir).name, sorted(authorization or {})])
        return {'status': 'control_installed'}
    monkeypatch.setattr(control_contract, 'check_installed', check_installed)
    monkeypatch.setattr(install_upgrade_control, 'install', install)

    def mount():
        log.append('mount')
        if name == 'mount_failure':
            raise RuntimeError('synthetic nginx failure')
        return {'status': 'mounted'}
    kwargs = dict(apply=name not in ('check', 'qa_only_check'), manager_factory=lambda b, p: Manager(log, p, options),
                  mount_function=mount, nginx_config=config,
                  database_function=migration('database', log, statuses, hook),
                  qa_history_function=migration('qa_history', log, statuses),
                  physical_index_function=migration('physical_index', log, statuses),
                  review_schema_function=migration('review_schema', log, statuses),
                  quote_index_function=migration('quote_index', log, statuses))
    return module, bundle, prefix, kwargs, log


def observe_deploy(tmp, name, monkeypatch):
    module, bundle, prefix, kwargs, log = deploy_inputs(tmp, name, monkeypatch)
    held = None
    if name == 'lock_busy':
        held = os.open(prefix / '.xunjia-incremental.lock', os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            outcome = ['ok', module.deploy(bundle, prefix, **kwargs)]
    except Exception as exc:
        outcome = failure(exc, tmp)
    finally:
        if held is not None:
            os.close(held)
    return scrub({'log': log, 'outcome': outcome, 'stderr': stderr.getvalue()}, tmp)


# ------------------------------------------------------- install_jump_maintenance.change

JUMP_CASES = ('check', 'check_uninstall', 'fresh', 'repeat', 'upgrade', 'fresh_start_fails', 'upgrade_start_fails',
              'recovery_fails', 'uninstall', 'uninstall_absent', 'wrong_host', 'unowned_service', 'transition',
              'enable_state', 'changed_during_check', 'readiness_fails', 'lock_busy', 'runtime_check_fails',
              'bundle_missing', 'python_path', 'upgrade_stopped_enabled', 'changed_files')


class Systemd:
    def __init__(self):
        self.active, self.enabled = False, False
        self.fail_start = self.fail_reload_after_failure = self.fail_check = False
        self.active_text = self.enabled_text = None
        self.toggle_after = None
        self.host = '172.26.64.36'
        self.calls = []
        self.failed = False

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == 'ip':
            return 0, '2: eth0    inet ' + self.host + '/24 brd x'
        if argv[0] != 'systemctl':
            return (1, '') if self.fail_check else (0, '{}')
        cmd = argv[1]
        if cmd == 'is-active':
            if self.active_text is not None:
                return 0, self.active_text
            return (0, 'active\n') if self.active else (3, 'inactive\n')
        if cmd == 'is-enabled':
            if self.toggle_after is not None:
                self.toggle_after -= 1
                if self.toggle_after < 0:
                    self.enabled = not self.enabled
                    self.toggle_after = None
            if self.enabled_text is not None:
                return 0, self.enabled_text
            return (0, 'enabled\n') if self.enabled else (1, 'disabled\n')
        if cmd == 'show':
            return 0, '4242\n'
        if cmd == 'start':
            if self.fail_start:
                self.fail_start = False
                self.failed = True
                return 1, ''
            self.active = True
        if cmd == 'daemon-reload' and self.failed and self.fail_reload_after_failure:
            return 1, ''
        if cmd == 'stop':
            self.active = False
        if cmd == 'enable':
            self.enabled = True
        if cmd == 'disable':
            self.enabled = False
        return 0, ''


def tree(root):
    rows = []
    for path in sorted(root.rglob('*')):
        rel = path.relative_to(root).as_posix()
        parts = rel.split('/')
        if 'install-backups' in parts and len(parts) > parts.index('install-backups') + 1:
            parts[parts.index('install-backups') + 1] = '<backup>'
        if path.is_symlink():
            rows.append(['/'.join(parts), 'link'])
        elif path.is_file():
            rows.append(['/'.join(parts), oct(path.stat().st_mode & 0o777), hashlib.sha256(path.read_bytes()).hexdigest()])
        else:
            rows.append(['/'.join(parts), 'dir'])
    return sorted(rows)


def observe_jump(tmp, name):
    bundle, root, systemd = tmp / 'bundle', tmp / 'host', Systemd()
    write(bundle / 'jump_maintenance.py', 'VERSION = 1\n')
    root.mkdir()
    readiness = []
    failing = []

    def ready(*args):
        readiness.append('ready')
        if failing:
            raise jump.InstallError('MAINTENANCE_STATUS_NOT_READY')

    def invoke(**kw):
        return jump.change(bundle, root=root, runner=systemd, python=kw.pop('python', '/usr/bin/python3'),
                           readiness=ready, **kw)
    if name in ('repeat', 'upgrade', 'upgrade_start_fails', 'recovery_fails', 'uninstall', 'changed_files',
                'upgrade_stopped_enabled', 'readiness_fails'):
        invoke(apply=True)
        systemd.calls.clear()
        readiness.clear()
    if name in ('upgrade', 'upgrade_start_fails', 'recovery_fails', 'upgrade_stopped_enabled', 'readiness_fails'):
        write(bundle / 'jump_maintenance.py', 'VERSION = 2\n')
    if name in ('fresh_start_fails', 'upgrade_start_fails', 'recovery_fails'):
        systemd.fail_start = True
    if name == 'recovery_fails':
        systemd.fail_reload_after_failure = True
    if name == 'readiness_fails':
        failing.append(True)
    if name == 'upgrade_stopped_enabled':
        systemd.active = False
    if name == 'wrong_host':
        systemd.host = '10.0.0.1'
    if name == 'unowned_service':
        systemd.enabled = True
    if name == 'transition':
        systemd.active_text = 'activating\n'
    if name == 'enable_state':
        systemd.enabled_text = 'masked\n'
    if name == 'changed_during_check':
        systemd.toggle_after = 1
    if name == 'runtime_check_fails':
        systemd.fail_check = True
    if name == 'bundle_missing':
        (bundle / 'jump_maintenance.py').unlink()
    if name == 'changed_files':
        write(root / jump.PROGRAM, 'foreign\n')
    held = None
    if name == 'lock_busy':
        (root / jump.STATE).mkdir(parents=True)
        held = os.open(root / jump.STATE / 'install.lock', os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    kwargs = {'apply': name not in ('check', 'check_uninstall'),
              'uninstall': name in ('check_uninstall', 'uninstall', 'uninstall_absent')}
    if name == 'python_path':
        kwargs['python'] = 'relative-python'
    try:
        result = invoke(**kwargs)
        if 'backup' in result:
            assert Path(result['backup']).parent == root / jump.STATE / 'install-backups'
            result['backup'] = '<backup>'
        outcome = ['ok', result]
    except Exception as exc:
        outcome = failure(exc, tmp)
    finally:
        if held is not None:
            os.close(held)
    return scrub({'calls': systemd.calls, 'outcome': outcome, 'readiness': readiness, 'tree': tree(root),
                  'service': [systemd.active, systemd.enabled]}, tmp)


# ------------------------------------------------------- golden digests

GOLDEN = {
    'runner': {
        'artifact_missing': '9e58dc8ad44a2ff15e03e29d16270e4bb237dfd8a5ad562f5d660d7373f61c9f',
        'artifact_present': '61e6b29aeb31487cec0a4992a88a93fb1a1629e13f97ac704463b34970d037fb',
        'bad_cwd': 'ef5c3fb4a25c0e3f4063809e2a1b8ec7484c71d1cf4961135c21d5cdd2a4dbcc',
        'bad_mode': 'e9b729d558a1db34d4eca8280fa23bdc85e5af025e37cc5cbba3e2086c302198',
        'bad_timeout': '31f6992b48109b017c2f66e8b46fdb85e21efc1d2f601a5a5cc8bf3359957898',
        'cancelled': '84c6402081c8eaadd07e1dfe44cde6edc6c9e98154e71d2ea44986fd4968c136',
        'empty_command': 'ef5c3fb4a25c0e3f4063809e2a1b8ec7484c71d1cf4961135c21d5cdd2a4dbcc',
        'existing_log': '730481146c424a7e1d96419e3d0be0d7eae4119fb50e1e71cfed62e55cda686f',
        'fail': '888f21f4b2605a5daf97edc61c1da37939d180c439c77e3367d19742669ed307',
        'missing_marker': 'b7a9984fb834376189b3eb88345ef60de7ae75b3ee001e3a94c4f83298253a03',
        'non_string_argument': 'ef5c3fb4a25c0e3f4063809e2a1b8ec7484c71d1cf4961135c21d5cdd2a4dbcc',
        'pass': '1d4fedf882d57d9e2707ce41fedf198d06fc79a19d7634470f6b3df1c29f5d56',
        'pytest_collect': 'de5e2de8d3f4d7f7d44459528a9e09d94ba97bcd881460926aae19e5876ed3bc',
        'pytest_inventory_mismatch': '3fe92d566b762d94261105a2a3a76ac42408c1a3000312d151efe62e0670edf9',
        'pytest_run': 'eac82126c2bc29964278f74345fcfc3bea912fbe41df6608bd18ac3007453c4d',
        'pytest_run_failure': '9b90eff45a7e1628a48666e0bf45f44c2f3bf2a11b7573213bfcd6a0ea1dbb08',
        'source_drift': 'ab28a7e37be9340a90ad4702f2e7fd974e168115313a76df520b3de90527e7b8',
        'timeout': '630126acaebf85000e21c02b56613b665c38cfd5ca373caf9484ccf2293d9378',
        'timeout_diagnostic_fails': 'abff4f77322221b318faaff3ec23018e062a62468641547c83bde191a2bdac24',
    },
    'collector': {
        'bad_zip': 'e928f46885d01f9b5a2b0e705cea3ee298f17653c958d0c39f0faf8d7067b345',
        'current_ok': 'eb9619f9f771356fdcb26f9e4072b001afd20f0e435f09e21250e2b85ed2ea5c',
        'current_set_mismatch': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'current_with_data_member': 'eb9619f9f771356fdcb26f9e4072b001afd20f0e435f09e21250e2b85ed2ea5c',
        'current_without_marker': 'e928f46885d01f9b5a2b0e705cea3ee298f17653c958d0c39f0faf8d7067b345',
        'escaping_hash': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'hashes_not_dict': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'legacy_marker_current': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'legacy_metadata_current': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'legacy_ok': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'legacy_require_current': '4e76bf15bde7173fb8666f7ab392591953c9c1f51c81d00c62bb7de86fcde552',
        'manifest_missing': 'e8148333f1327aae489cc76afd9f5f4bd1e02e1d6b309324fc3dc9cd77377060',
        'manifest_symlink': 'e8148333f1327aae489cc76afd9f5f4bd1e02e1d6b309324fc3dc9cd77377060',
        'manifest_without_wheel_name': '7e275ac08a1e338b9263a147e0975781e923fe31b91d3c6823f2be480bfe5f6f',
        'marker_hash_mismatch': '6cf7b631f572b82ebba636d8b6b3308da3688766fb2ce2f0e1bb026eb62cd8d6',
        'marker_syntax': '28647a53c938acaebed8f0b9d845aa4006bba1338f399d0795a3ac1ea6497bfe',
        'marker_value_error': '28647a53c938acaebed8f0b9d845aa4006bba1338f399d0795a3ac1ea6497bfe',
        'members_mismatch': 'e928f46885d01f9b5a2b0e705cea3ee298f17653c958d0c39f0faf8d7067b345',
        'metadata_marker_mismatch': 'd570a85742ed9607fadd36d3791070739be47edd0ed45f0cd9298fad25d58a67',
        'metadata_other_name': 'd570a85742ed9607fadd36d3791070739be47edd0ed45f0cd9298fad25d58a67',
        'payload_drift': '2a6632e9fe7bc04fff6141647a28702aa51bca758c205a505f6070213b316152',
        'sha_mismatch': '7e275ac08a1e338b9263a147e0975781e923fe31b91d3c6823f2be480bfe5f6f',
        'source_drift': '2bee6468670d6a22e38276a061077d36c35e7442f9267e3b895431df139d95b7',
        'source_symlink': '2bee6468670d6a22e38276a061077d36c35e7442f9267e3b895431df139d95b7',
        'wheel_missing': 'f1f161322a4bef3ee81c49b0532356d527a5bc2de8385313508e3a0023734ddd',
        'wheel_name_mismatch': '7e275ac08a1e338b9263a147e0975781e923fe31b91d3c6823f2be480bfe5f6f',
        'wheel_symlink': 'f1f161322a4bef3ee81c49b0532356d527a5bc2de8385313508e3a0023734ddd',
    },
    'render': {
        'arm_missing': '39ccfd0f23b5f2154fee6abe78b148bb7893a9b58bfe11e3e1eae3591be80b34',
        'collector_missing': '61f1fe999ca4310d007ab0f780a5acd95333b50de38ad265675a72c8b2a2aade',
        'dirty_payload': 'fe87c894b1e9377d1c2e51be8f18f37cc6b2abafa89bbe2ce65483bc0c1a62d9',
        'frontend_missing': 'ae7213c75732c8986f039159e96a1eb412965fe9ff6cfa694121ea9862218f9e',
        'full': '597cefd4c37f46e069c7f46dd1fdf74105e0bbb28f370c03adef6298b55afacc',
        'full_arm_rollback': 'bb17bcdde20ef14fb5ad4e3cc924c279f8c223bfac6bdad41a18123afd35c7a3',
        'incomplete_exists': 'e4a6a0729c024f7d3e777a89ab8e1e198ec9fce34eeeec52537512ee95f4f824',
        'input_symlink': 'd8687d39316a2f78fa22c8acea0250497a2932edee19aad8d9466b444a571620',
        'minimal': '82e38bea8ce8b6996ab1bb64379ccdc822d089b04e08e3d8d4386c13a0a68e53',
        'minimal_bootstrap': '87103d628df1338c4a980b53658fa15cf586d34e69b28654b0bc3717a6e8fbe0',
        'output_exists': 'c715887a5d61726d4cff8f57156efdf235907547c2946809eb4193ef8346af2c',
        'pip_ambiguous': '058ea1a2cf38f0b829a7429ac9974e66b181d480bbac5b489c89617029ca34af',
        'signed': 'a5c22b489e5e8afc4cb1ca373ace35766fd06d299931db4aa4d928549f962eb3',
        'sql_drift': '624367ef9913fedb547905d4e56759d99b9b02c9a0e96ab4eb505215d86b6e4a',
        'template_secret': '2abd2dbfdfb52c7b74b68936f8ebba18f559489ea3e6ed6b2792014d0d6c8e4a',
        'wheelhouse_missing': '3083ebefca6501f5261688b5392fc370d8a954465b709f80b8a54e98119fa4e1',
    },
    'build': {
        'automatic_reply': 'ede925933943072acd9777ae9c33ea064b7dbb64292830c857a58ac0904ca881',
        'automatic_reply_incomplete': '78889a9cf23e489ec7920529251f3847d754941f6918110ae66d44b942a0e105',
        'basic': '8ed0a0581763dc2139ab0adeda539664294d015c9129c5093d9daae94d0de891',
        'boolean_sequence': '793ec52b7978dd830d0132886ebca0b5332f5fdc990561936c717ce4896554e0',
        'control': '034e0c3e212cf6605fb4f4224b7764785a23bcbed4a5ae37392586655506457c',
        'control_incomplete': '377a05317b6558b9e13a56bfceb813b6e2bd564b09dbc20b6ea30440b1fda64b',
        'control_rejected': 'a310b3d1b12f41fe3602ae9839f4ac56ce4b8f8bbb9f7682cda979ecb122bf64',
        'invalid_sequence': '793ec52b7978dd830d0132886ebca0b5332f5fdc990561936c717ce4896554e0',
        'no_baseline': 'b16186e71c90dc7087392e84b9a6337c2692df87005eab8f7ab354f33fc272ca',
        'optional_reply': '78889a9cf23e489ec7920529251f3847d754941f6918110ae66d44b942a0e105',
        'output_exists': '1bb8abaf13e419a4816bf01abd107b7aa239955a265eb59122884a128d4cec33',
        'physical_index': 'f0239ff9c0935a8725457c052c6fc9091d82de8489d86d0884d0c12a8c374657',
        'qa_history': 'b3e10599ed35ba52f018c78ebc1b04e985ea8183c531f5e60ff727516983cb36',
        'qa_history_incomplete': '5771f574cdb4f1801a804fc32e8c677151679b2af60e5142e807e9085006c051',
        'quote_index': '49a86d66e13b4dd5ef5b603dbd0ad6f5e2a167dd647bae63ba05b10121caf81c',
        'release_sequence': '7db942c1215c4292db5b3644855667d7f5957df0bbb36373929568b870f95d2d',
        'review_schema': '15cb6886ba3c15bc3deefdede1c11db4515e2ef86092fb4b3bd3f58cf9157d7b',
        'schema_rejected': 'bf98cb161feae30a7a51d9ae36a5eda187b8fcd36bb82a81bcdc46367ac8c239',
        'signature': 'a6365da3d192937c3803e890f91f2f0d3ac9ae2ac0abeeadffb23deeeb0093fc',
        'site_config': '5b9f1a4601f20fe0a7cb74f5926fed7478ed3f05f4a4261589c2f8cad43f171f',
        'stale_signature': '69d8201ec2768d6337471c211040cbf914b4ab44de89260a4bef38272c89678e',
    },
    'deploy': {
        'all_migrations': '5922715dc6b9f845851a72a5deb2d3c850cf1e36ec891b0d7a2c4b0a55280016',
        'apply': 'de74f7f2fc5abee8f16b5afe59c7cd0f8f572279b38202452e0050cf4026f812',
        'automatic_no_ddl': '9098d204abe070f89114d04953bd93c1e54b794288c05fc019712ba92e4284cc',
        'check': 'dd0d3d613c71801a752765354e8d00e23540ed30ffa087498c35946fd2b344ff',
        'config_changed_during_check': 'b5f834663473bac7181d6d962a6273416c91461e6a30f0e37aa28eccc757cbd1',
        'config_changed_during_upgrade': '343c89fdd3c987f9d89a41a6388d8f0342eb259d5f549aaf7b98bab65a99cce6',
        'control': '77a4e251d0071a06d90cef85cae7ac87cf00731160a5822fa911471efc1e02f1',
        'control_rejected': '76b887beabfb48cfae99356a3f83505045231c281ab405eadaee1d90abf76250',
        'lock_busy': '8d7ac67a4ac268e82e06cbf2ea2597bd9d897351c6ba144fde98055a6fc4e822',
        'metadata_mismatch': '60bd7ad87bf23c9ac94424c5985298eff3247de9634964922f977873ad13e411',
        'missing_install': '474850b3692600bb3fdea36caa51531d27e02928e25976a79a7df0e2bac23010',
        'mount_failure': 'e166439f4fb461379d929003975a9271268802405aed822caca3e8552fc7c9f7',
        'qa_only_check': '3540801e4b03b7b6fbaeec7f93cfa7107c8e81ac4f2b79eca67cd592cd32fcd7',
        'same_build': '7d1da29f06edf9adbb6c3b18dc27b555e88a0535a723047c6317cc8538a8c5c4',
        'same_build_applied': '03bd16539867317018aca7c07317f2604932bb09343fcf763674985c640f7453',
        'same_build_pending': 'f5936042357508caf61cfd883ad80e3c9cf262e857caf28aad2306aea72edf31',
        'service_inactive': '9f3bd3b0f1db6c85a5e322f048b45693f6537019a5b26b749891e223441d5ab8',
        'stop_boundary_missed': '4ffa8b59bc56baaba773ddd70de8cddfc3b9c8bfa696faac368a5fd63571f263',
        'unsupported_install': '009de063434a4f0dc884ad5ea74529f78831a925fac063ccea75f8cf0482cd71',
    },
    'jump': {
        'bundle_missing': '9bbf6be04adf61cbe2591a2102547dd684acbbed65f98829ec8d16b235b0eec7',
        'changed_during_check': '780742f5fa6bffbefd4a7e2d2dc3ce4a875db48d50cc3664c364045954354603',
        'changed_files': 'ea13db129ce5263a6ae714b406700f2c4a9c982a0b301f027821bcf058fc7114',
        'check': 'ac17b98908928b67b22be3707333898e04d6d4b3fd0399e9f1732f7e9ce3236a',
        'check_uninstall': 'd7da79d9522ade4498393f436b5e46259f8a0083729417e0ba0c397d8bee8f2a',
        'enable_state': 'b2b8bb97229d23ded303c9738bc3f3ab0b0ffc7cb96b9a554927330ad62a6919',
        'fresh': '0bb51e48c576e52356486d40741c18741e40f9dff621f2490aa0b81018c487a6',
        'fresh_start_fails': '2112a3653147eb57d898200acd92a936cd5225f4d669b7c754bb3b1d5ad449aa',
        'lock_busy': '6778f09f8b46a7f0800b219238a40a0417bb7b7e8e55af21fd69eaffce856a49',
        'python_path': 'ea3a65747b8a93111c2f4aaacc6c79bc5e1cf096351b8de7b322fc8cbe4fc25f',
        'readiness_fails': 'f262ed76c4b5ed741b5b452720b146abfc8b63a142b8bc5f8812ea3d733c732a',
        'recovery_fails': '4f583d752461bb2f33397e503290a9a1aa42bbc237917a4ded1bbc99fce175e8',
        'repeat': 'aa78e86d0fd397b7e7376c969e92535278cf2e5f4c71074b60b1fc3c36be3b40',
        'runtime_check_fails': 'c792bdddfd20ddea7d84d064a899dc8e534c7465fcfca6e83f7b76e07556612d',
        'transition': '8c6da2be2c46011ba714c6beac39b0a1af3b7c8347fb9b1b759f5379db3b0aac',
        'uninstall': '49323ba80506cc2ddb7b4bf6c9990a85499a86ab2da0510034a56e0ab9538465',
        'uninstall_absent': '8722f29cb23e22116b6260e204d4c191a27873d3ef0860a4770ffa7e37c3b275',
        'unowned_service': '8b1d30c8f09936f65aeb21b9626bb945e153f7b2769ae14aa773ec9c3461af68',
        'upgrade': 'fe47571cfc3cbffbfcd6b18c593358493f2b698f6e7d070bf93fa39e1ff47b6e',
        'upgrade_start_fails': '6c6ca7b1d1950d2e76fb873ae2947e0ed103e51928f7444b1a9e10b2596adf98',
        'upgrade_stopped_enabled': 'dad598aeb20d783e96d9206bba0a0bd77db00394e0f424ff0450d39d9b13da7c',
        'wrong_host': '306fd444780bb289c5a97ac214a2e14822b5235f40a1c5128f1a2781c648876c',
    },
}


def check(kind, name, observation):
    expected = GOLDEN.get(kind, {}).get(name)
    assert expected == digest(observation), json.dumps(observation, indent=1, sort_keys=True)[:20000]


@pytest.mark.parametrize('name', RUNNER_CASES)
def test_process_runner_classification_matches_pre_refactor(tmp_path, name):
    check('runner', name, observe_runner(tmp_path, name))


@pytest.mark.parametrize('name', COLLECTOR_CASES)
def test_collector_files_matches_pre_refactor(tmp_path, monkeypatch, name):
    check('collector', name, observe_collector(tmp_path, name, monkeypatch))


@pytest.mark.parametrize('name', RENDER_CASES)
def test_render_package_manifest_matches_pre_refactor(tmp_path, monkeypatch, name):
    check('render', name, observe_render(tmp_path, name, monkeypatch))


# 黄金值覆盖控制进程和恢复页。19 点维护窗口、SSO 换号/注销及跨页会话同步改变来源字节；胶囊、基线、签名记录和压缩载荷仍整份精确比较。 控制端认证账本及存活/就绪路由也按批准的来源字节核对。
@pytest.mark.parametrize('name', BUILD_CASES)
def test_incremental_capsule_matches_pre_refactor(tmp_path, monkeypatch, name):
    check('build', name, observe_build(tmp_path, name, monkeypatch))


@pytest.mark.parametrize('name', DEPLOY_CASES)
def test_incremental_deploy_call_sequence_matches_pre_refactor(tmp_path, monkeypatch, name):
    check('deploy', name, observe_deploy(tmp_path, name, monkeypatch))


@pytest.mark.parametrize('name', JUMP_CASES)
def test_jump_installer_transaction_matches_pre_refactor(tmp_path, name):
    check('jump', name, observe_jump(tmp_path, name))
