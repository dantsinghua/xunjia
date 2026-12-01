"""2026-11-30 deployment/unattended-upgrade review fixes; all systemd, nginx and DB actors are synthetic."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'deploy'))

from deploy import database_upgrade as database
from deploy import qa_history_migration as migration
from deploy import remote_upgrade as worker
from deploy import control_contract
from deploy import release_signature
from deploy import sysutil
from deploy.upgrade_supervisor import apply_budget, RELEASE_APPLY_SECONDS
from relay import upgrade_package as package
from server import upgrade_control as control_module
from server import upgrade_automation as automation
from server import upgrade_retention as retention
from server.qa_history import QAHistory
from server.upgrade_control import UpgradeControl, UpgradeStore, check_release_sequence
from tests.release.test_fresh_offline_contract import DatabaseDouble, DSN, CONFIRM
from tests.developer.test_fresh_install_impl import fixture as fresh_fixture
from tests.acceptance.test_remote_upgrade_20261030 import installation, signing, job, private_file  # noqa: F401


def keypair():
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, private, public


# 1. Fresh install: typed confirmation, backup proof, quarantine instead of rmtree.

def test_fresh_database_drop_requires_typed_confirmation_before_any_ddl(tmp_path, monkeypatch):
    connection = DatabaseDouble()
    monkeypatch.setattr(database, 'require_service_stopped', lambda _: None)
    with pytest.raises(database.UpgradeError, match='CONFIRM_DROP_REQUIRED'):
        database.run_fresh({'XUNJIA_DATABASE_URL': DSN}, tmp_path / 'a', apply=True, connect=lambda **_: connection)
    with pytest.raises(database.UpgradeError, match='CONFIRM_DROP_MISMATCH'):
        database.run_fresh({'XUNJIA_DATABASE_URL': DSN}, tmp_path / 'b', apply=True,
                           connect=lambda **_: pytest.fail('mismatch must fail before connect'),
                           confirm_drop='xunjia_business@other-host')
    assert not any(sql.startswith(('DROP', 'CREATE')) for sql, _ in connection.sql)


def test_populated_tables_need_backup_proof_and_its_digest_is_journaled(tmp_path, monkeypatch):
    monkeypatch.setattr(database, 'require_service_stopped', lambda _: None)
    monkeypatch.setattr(database, 'schema_health', lambda _: {'ready': True})
    connection = DatabaseDouble()
    connection.populated = {'legacy_3'}
    check = database.run_fresh({'XUNJIA_DATABASE_URL': DSN}, tmp_path / 'check', connect=lambda **_: connection)
    assert check['populated_tables'] == ['legacy_3'] and check['backup_proof_required'] is True
    assert check['confirm_drop'] == CONFIRM
    with pytest.raises(database.UpgradeError, match='POPULATED_TABLES_REQUIRE_BACKUP_PROOF'):
        database.run_fresh({'XUNJIA_DATABASE_URL': DSN}, tmp_path / 'refused', apply=True,
                           connect=lambda **_: connection, confirm_drop=CONFIRM)
    assert not any(sql.startswith('DROP') for sql, _ in connection.sql)
    proof = tmp_path / 'backup.sql.gz'
    proof.write_bytes(b'synthetic verified backup')
    connection = DatabaseDouble()
    connection.populated = {'legacy_3'}
    from tests.developer.test_fresh_install_impl import _fixture_restore_receipt
    with _fixture_restore_receipt(proof, CONFIRM):
        result = database.run_fresh({'XUNJIA_DATABASE_URL': DSN}, tmp_path / 'apply', apply=True,
                                connect=lambda **_: connection, confirm_drop=CONFIRM, backup_proof=proof)
    assert result['status'] == 'FRESH_SCHEMA_VERIFIED'
    journal = json.loads((tmp_path / 'apply/ddl-journal.json').read_text())
    assert journal['consent']['backup_proof']['sha256'] == hashlib.sha256(proof.read_bytes()).hexdigest()
    assert journal['consent']['populated_tables'] == ['legacy_3']


def test_fresh_install_refuses_before_stop_and_quarantines_old_prefix(tmp_path, monkeypatch):
    fresh, manager, _ = fresh_fixture(tmp_path, monkeypatch)
    with pytest.raises(fresh.DeployError, match='FRESH_CONFIRM_DROP_REQUIRED'):
        fresh.run_fresh_install(manager, apply=True)
    with pytest.raises(fresh.DeployError, match='FRESH_BACKUP_PROOF_REQUIRED'):
        fresh.run_fresh_install(manager, apply=True, confirm_drop='xunjia_business@db')
    inside = manager.prefix / 'state/backup-inside.dump'
    inside.write_bytes(b'inside')
    with pytest.raises(fresh.DeployError, match='FRESH_BACKUP_PROOF_INVALID'):
        fresh.run_fresh_install(manager, apply=True, confirm_drop='xunjia_business@db', backup_proof=inside)
    inside.unlink()
    assert manager.events == [] and (manager.prefix / 'state/old').read_text() == 'old-state'
    check = fresh.run_fresh_install(manager)
    assert check['confirm_drop'] == 'xunjia_business@db' and check['backup_proof_required'] is True
    proof = tmp_path / 'backup.dump'
    proof.write_bytes(b'operator backup')
    from tests.developer.test_fresh_install_impl import _fixture_restore_receipt
    with _fixture_restore_receipt(proof, 'xunjia_business@db'):
        result = fresh.run_fresh_install(manager, apply=True, confirm_drop='xunjia_business@db', backup_proof=proof)
    kept = Path(result['old_prefix_quarantined'])
    assert result['old_prefix_removed'] is False and (kept / 'state/old').read_text() == 'old-state'
    record = json.loads(kept.with_name(kept.name + '.json').read_text())
    assert record['backup_proof']['sha256'] == hashlib.sha256(b'operator backup').hexdigest()
    assert retention._in_namespace(kept, 'quarantine', SimpleNamespace(root=manager.prefix / 'state/upgrade'),
                                   manager.prefix)


def test_fresh_cli_passes_consent_to_controller(monkeypatch, tmp_path):
    import manager
    import fresh_install
    seen = {}
    monkeypatch.setattr(fresh_install, 'run_fresh_install', lambda m, **kw: seen.update(kw) or {'status': 'x'})
    monkeypatch.setattr(sys, 'argv', ['manager.py', 'fresh-install', '--apply', '--prefix', str(tmp_path / 'xunjia'),
                                      '--confirm-drop', 'xunjia_business@db', '--backup-proof', str(tmp_path / 'b')])
    manager.main()
    assert seen == {'apply': True, 'confirm_drop': 'xunjia_business@db', 'backup_proof': tmp_path / 'b'}


# 2. INSTALLER_STOP_NOT_CONFIRMED is recoverable rather than a permanent barrier.

def test_installer_stop_unconfirmed_is_recoverable_in_status_resume_and_manual(installation, monkeypatch):
    case = installation
    identity = job(case, 'unknown', 'INSTALLER_STOP_NOT_CONFIRMED')
    assert case.ctl.status('operator')['job']['can_recover'] is True
    checked, recovered = [], []
    monkeypatch.setattr(control_module, '_unit_quiescent', lambda prefix, unit: checked.append(unit) or True)
    monkeypatch.setattr(worker, 'recover_interrupted', lambda store, prefix, job, stage, **kw: recovered.append(job['code']))
    case.ctl.resume()
    assert recovered == ['INSTALLER_STOP_NOT_CONFIRMED']
    # Manual recovery requires only the originating worker to be ended; the installer is stopped by recovery.
    monkeypatch.setattr(control_module, '_unit_quiescent',
                        lambda prefix, unit: '-apply-' not in unit or pytest.fail('apply unit is stopped by recovery'))
    case.ctl.recover('operator', identity)
    recovery = case.store.get('recovery:' + identity)
    assert recovery['manual_request']['state'] == 'pending' and recovery['original_code'] == 'INSTALLER_STOP_NOT_CONFIRMED'


def test_recovery_stops_installer_before_restoring_baseline(installation, monkeypatch):
    case = installation
    identity = job(case, 'unknown', 'INSTALLER_STOP_NOT_CONFIRMED')
    stage = case.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(case.baseline))
    events = []
    monkeypatch.setattr(worker, 'stop_installer', lambda unit, prefix: events.append(('stop', unit)))
    monkeypatch.setattr(worker, 'recover_job', lambda prefix, job_id, baseline, **kw:
                        events.append(('restore', job_id)) or {'rollback': 'restored', 'health': 'ready',
                                                                'previous_build': baseline['build_id']})
    worker.recover_interrupted(case.store, case.prefix, case.store.job(identity), stage)
    assert events == [('stop', 'xunjia-upgrade-apply-' + identity + '.service'), ('restore', identity)]
    assert case.store.job(identity)['state'] == 'failed'
    assert case.store.job(identity)['code'] == 'UPGRADE_ROLLBACK_SUCCEEDED'


@pytest.mark.parametrize('busy', ['xunjia-upgrade-', 'xunjia-upgrade-apply-'])
def test_resolve_job_cli_checks_both_units(installation, monkeypatch, busy):
    from deploy import enable_remote_upgrade as admin
    identity = job(installation, 'unknown', 'INSTALLER_STOP_NOT_CONFIRMED')
    monkeypatch.setattr(admin, '_unit_quiescent', lambda prefix, unit: unit != busy + identity + '.service')
    with pytest.raises(ValueError, match='WORKER_NOT_PROVEN_STOPPED'):
        admin.reconcile(installation.prefix, identity, 'failed')


# 14. Resume dispatch table.

@pytest.mark.parametrize('state,code,recovery,recovery_job,expected', [
    ('unknown', 'UPGRADE_FINALIZATION_UNCONFIRMED', {}, None, 'finalize'),
    ('succeeded', '', {}, None, 'idle'),
    ('failed', 'X', {'manual_request': {'state': 'rejected'}}, None, 'refused'),
    ('failed', 'X', {}, 'job', 'not_pending'),
    ('unknown', 'UPGRADE_ROLLBACK_FAILED', {}, None, 'continue'),
    ('unknown', 'INSTALLER_STOP_NOT_CONFIRMED', {}, 'job', 'continue'),
    ('installing', '', {}, None, 'continue'),
    ('unknown', 'UPGRADE_ROLLBACK_FAILED', {'manual_request': {'state': 'pending', 'owner': 'intruder'}}, None, 'revoked'),
])
def test_resume_state_transition_table(installation, state, code, recovery, recovery_job, expected):
    case = installation
    identity = job(case, state, code)
    if recovery:
        case.store.set('recovery:' + identity, recovery)
    action, _ = case.ctl._resume_action(case.store, case.store.job(identity), case.ctl.configured(),
                                        recovery_job=identity if recovery_job else None)
    assert action == expected
    assert set(control_module.RESUME_HANDLERS) == {'finalize', 'revoked', 'refused', 'not_pending', 'idle', 'continue'}


# 10/19. Status redaction, operator-only diagnostics, read-only GET.

def test_status_hides_blockers_from_non_operators_and_is_read_only(installation, monkeypatch):
    case = installation
    identity = job(case, 'installing')
    monkeypatch.setattr(control_module.time, 'time', lambda: 1800000000 + 100)
    (case.prefix / 'control').mkdir(exist_ok=True)
    before = case.store.path.read_bytes()
    other = case.ctl.status('other')
    assert other['can_operate'] is False and 'blockers' not in other
    assert identity not in other.get('hint', '') and other['job']['state'] == 'unknown'
    assert case.store.path.read_bytes() == before and case.store.job(identity)['state'] == 'installing'
    operator = case.ctl.status('operator')
    assert operator['can_operate'] is True and operator['blockers']
    with pytest.raises(PermissionError):
        case.ctl.require_evidence_access('other', identity)
    case.ctl.require_evidence_access('operator', identity)
    case.ctl.resume()
    assert case.store.job(identity)['code'] == 'UPGRADE_WORKER_INTERRUPTED'


# 3. Timeout budgets.

def test_apply_budget_covers_every_bounded_stage(tmp_path):
    capsule = tmp_path / 'upgrade.py'
    capsule.write_text('CAPSULE = ' + repr({'independent_upgrade_control': True, 'automatic_qa_history_migration': True,
                                           'automatic_physical_index_migration': True}) + '\n')
    assert apply_budget(capsule) == RELEASE_APPLY_SECONDS + 1900 + 2 * 3900
    assert apply_budget(tmp_path / 'missing.py') == RELEASE_APPLY_SECONDS > 900 + 5 * 240 + 2 * 120 + 45 + 180


def test_migration_connection_uses_long_ddl_read_timeout():
    seen = {}
    class Connection:
        def select_db(self, name): pass
        def close(self): pass
    with database.migration_connection({'read_timeout': 30}, lambda **kw: seen.update(kw) or Connection(),
                                       lambda c: None, ValueError, 'X'):
        pass
    assert seen['read_timeout'] == database.DDL_READ_TIMEOUT >= 1800


def test_ddl_timeout_with_existing_table_is_verified_not_unknown(tmp_path, monkeypatch):
    prefix = tmp_path / 'site'
    env = prefix / 'config/xunjia.env'
    env.parent.mkdir(parents=True)
    env.write_text('XUNJIA_DATABASE_URL=' + DSN + '\n')
    env.chmod(0o600)
    created = set()
    class Connection:
        def select_db(self, name): pass
        def close(self): pass
        def begin(self): pass
    def inspect(connection):
        return {name: True for name in created}
    def execute(connection, sql):
        created.add(sql.split('`')[3])
        raise TimeoutError('client read timeout; server finished')
    monkeypatch.setattr(migration, 'inspect', inspect)
    monkeypatch.setattr(migration, 'execute', execute)
    monkeypatch.setattr(migration, 'verify_server', lambda _: None)
    monkeypatch.setattr(migration, 'transfer', lambda *a, **k: {'verified_rows': {}, 'missing_rows': 1, 'unmarked_rows': 0})
    monkeypatch.setattr(migration, 'query', lambda *a, **k: None)
    with pytest.raises(migration.MigrationError, match='QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY'):
        migration.run(prefix, apply=True, connect=lambda **_: Connection())
    journal = json.loads((prefix / 'deployments/qa-history-migration/journal.json').read_text())
    assert [step['status'] for step in journal['steps'].values()] == ['VERIFIED']


def test_index_exists_reads_exact_complete_columns():
    rows = [{'SEQ_IN_INDEX': 1, 'COLUMN_NAME': 'state', 'SUB_PART': None},
            {'SEQ_IN_INDEX': 2, 'COLUMN_NAME': 'expires_at', 'SUB_PART': None}]
    class Connection:
        def cursor(self):
            return SimpleNamespace(execute=lambda sql, args: None, fetchall=lambda: rows, close=lambda: None)
    assert database.index_exists(Connection(), 'xj2_command', 'idx', ['state', 'expires_at'])
    assert not database.index_exists(Connection(), 'xj2_command', 'idx', ['state'])


# 5. Database name.

def test_preflight_requires_xunjia_business_schema():
    import manager
    manager.require_business_database({'XUNJIA_DATABASE_URL': DSN})
    with pytest.raises(manager.DeployError, match='CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS'):
        manager.require_business_database({'XUNJIA_DATABASE_URL': DSN.replace('xunjia_business', 'xunjia_other')})
    assert database.DATABASE == migration.DATABASE == sysutil.DATABASE == 'xunjia_business'


# 7. QA migration is batched: queries do not grow with rows; backups open once.

@pytest.fixture
def qa_pair(tmp_path, monkeypatch):
    history = QAHistory(tmp_path / 'source.db')
    target = sqlite3.connect(tmp_path / 'target.db')
    target.row_factory = sqlite3.Row
    for name, columns in migration.SCHEMA.items():
        target.execute('CREATE TABLE ' + name + ' (' + ','.join('`' + key + '` ' +
            ('REAL' if kind == 'double' else 'TEXT') + (' PRIMARY KEY' if key == next(iter(columns)) else '')
            for key, (kind, length) in columns.items()) + ')')
    sql = lambda statement: statement.replace('`xunjia_business`.', '').replace('%s', '?').replace(' FOR UPDATE', '')
    calls = []
    def query(connection, statement, args=(), one=False):
        calls.append(statement)
        cursor = target.execute(sql(statement), args)
        if one:
            row = cursor.fetchone()
            return dict(row) if row else None
        return [dict(row) for row in cursor.fetchall()]
    monkeypatch.setattr(migration, 'query', query)
    monkeypatch.setattr(migration, 'write', lambda c, s, a=(): pytest.fail('per-row write'))
    monkeypatch.setattr(migration, 'write_many', lambda c, s, rows: calls.append(s) or target.executemany(sql(s), rows))
    def transfer(apply, **options):
        with target:
            with migration.sqlite_source(history.path) as source:
                return migration.transfer(target, source, set(migration.SCHEMA), 'synthetic-source', apply=apply, **options)
    yield history, target, transfer, calls
    target.close()


def completed(history, sid, request):
    tid, _ = history.claim('owner', sid, request, 'question ' + request)
    history.finish('owner', tid, {'answer': 'answer ' + request})


@pytest.mark.parametrize('turns', [1, 40])
def test_transfer_round_trips_do_not_grow_with_rows(qa_pair, turns):
    history, target, transfer, calls = qa_pair
    sid = history.create('owner')['id']
    for index in range(turns):
        completed(history, sid, 'request-' + str(index))
    first = transfer(True)
    assert first['missing_rows'] == turns + 1 + 1
    assert len(calls) <= len(migration.SCHEMA) + 3 * len(migration.SCHEMA)
    del calls[:]
    again = transfer(False)
    assert again['missing_rows'] == again['unmarked_rows'] == 0 and len(calls) == len(migration.SCHEMA)
    assert target.execute('SELECT COUNT(*) FROM xj2_qa_turn').fetchone()[0] == turns


def test_legacy_baseline_opens_each_backup_once(tmp_path, monkeypatch):
    prefix = tmp_path / 'site'
    env = prefix / 'config/xunjia.env'
    env.parent.mkdir(parents=True)
    env.write_text('XUNJIA_DATABASE_URL=' + DSN + '\n')
    env.chmod(0o600)
    folder = prefix / 'deployments/qa-history-migration'
    folder.mkdir(parents=True, mode=0o700)
    history = QAHistory(prefix / 'state/qa-history.db')
    sid = history.create('owner')['id']
    for index in range(5):
        completed(history, sid, 'request-' + str(index))
    with migration.sqlite_source(history.path) as source:
        migration.retain_backup(source, folder, migration.source_summary(source))
    opened = []
    original = migration.sqlite_source
    monkeypatch.setattr(migration, 'sqlite_source', lambda path: opened.append(Path(path).name) or original(path))
    class Connection:
        def select_db(self, name): pass
        def close(self): pass
    lookups = []
    def transfer(connection, source, present, identity, *, apply=False, legacy_baseline=None):
        for name, row in migration.source_rows(source):
            lookups.append(legacy_baseline(name, row, lambda marker: None))
        return {'verified_rows': {}, 'missing_rows': 0, 'unmarked_rows': 0}
    monkeypatch.setattr(migration, 'transfer', transfer)
    monkeypatch.setattr(migration, 'verify_server', lambda _: None)
    monkeypatch.setattr(migration, 'inspect', lambda _: set(migration.SCHEMA))
    monkeypatch.setattr(migration, 'query', lambda *a, **k: {'value': 1.0})
    migration.run(prefix, connect=lambda **_: Connection())
    assert len(lookups) >= 7 and lookups == [None] * len(lookups)
    assert sum(name.startswith('source-') for name in opened) == 1


# 6. Frozen bootstrap changes need an exact signed authorization.

def control_layout(tmp_path, installed_bytes):
    bundle, prefix = tmp_path / 'bundle', tmp_path / 'prefix'
    (bundle / 'deploy').mkdir(parents=True)
    for name in ('control_bootstrap.py', 'common.py', 'mount_bootstrap.py'):
        (bundle / 'deploy' / name).write_bytes((ROOT / 'deploy' / name).read_bytes())
    (bundle / 'requirements.lock').write_bytes(b'locked')
    control = prefix / 'control'
    (control / 'bootstrap_lib').mkdir(parents=True)
    for destination, source in control_contract.FROZEN.items():
        data = control_contract.bootstrap_bytes(bundle, source)
        (control / destination).write_bytes(installed_bytes.get(destination, data))
    return bundle, prefix


def test_bootstrap_replacement_needs_exact_authorization(tmp_path):
    old = b'# previously reviewed bootstrap\n'
    bundle, prefix = control_layout(tmp_path, {'bootstrap.py': old})
    with pytest.raises(ValueError, match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        control_contract.check_installed(bundle, prefix, installing=True)
    new = hashlib.sha256((ROOT / 'deploy/control_bootstrap.py').read_bytes()).hexdigest()
    wrong = {'bootstrap': {'bootstrap.py': {'from': ['0' * 64], 'to': new}}}
    with pytest.raises(ValueError, match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        control_contract.check_installed(bundle, prefix, installing=True, authorization=wrong)
    right = {'bootstrap': {'bootstrap.py': {'from': [hashlib.sha256(old).hexdigest()], 'to': new}}}
    plan = control_contract.check_installed(bundle, prefix, installing=True, authorization=right)
    assert plan['bootstrap_replacements'] == {'bootstrap.py': {'before': hashlib.sha256(old).hexdigest(), 'after': new}}


def test_builder_authorization_and_journaled_replace_restore(tmp_path):
    import install_upgrade_control as installer
    base, target = tmp_path / 'base', tmp_path / 'target'
    for root, data in ((base, b'# old bootstrap\n'), (target, (ROOT / 'deploy/control_bootstrap.py').read_bytes())):
        (root / 'deploy').mkdir(parents=True)
        (root / 'deploy/install_upgrade_control.py').touch()
        (root / 'deploy/control_bootstrap.py').write_bytes(data)
        for name in ('common.py', 'mount_bootstrap.py'):
            (root / 'deploy' / name).write_bytes((ROOT / 'deploy' / name).read_bytes())
        (root / 'requirements.lock').write_bytes(b'locked')
    with pytest.raises(ValueError, match='CONTROL_BOOTSTRAP_CHANGED_REVIEW_REQUIRED'):
        control_contract.check_baseline(base, target)
    changes = control_contract.check_baseline(base, target, authorize=True)['changes']
    authorization = control_contract.merge_authorization([changes])
    assert list(authorization['bootstrap']) == ['bootstrap.py']
    root = tmp_path / 'control'
    (root / 'bootstrap_lib').mkdir(parents=True)
    (root / 'bootstrap.py').write_bytes(b'# old bootstrap\n')
    change = {'path': 'bootstrap.py', 'before': changes['bootstrap.py']['from'], 'after': changes['bootstrap.py']['to']}
    installer.replace_bootstrap(target, root, [change])
    assert (root / 'bootstrap.py').read_bytes() == (target / 'deploy/control_bootstrap.py').read_bytes()
    installer.restore_bootstrap(root, [change])
    assert (root / 'bootstrap.py').read_bytes() == b'# old bootstrap\n'


def test_frozen_mount_pin_matches_reviewed_bytes_and_keeps_previous_identity():
    digest = hashlib.sha256((ROOT / 'deploy/mount_bootstrap.py').read_bytes()).hexdigest()
    assert digest == control_contract.MOUNT_SHA256
    assert 'e4a33ec8c97c516b789529543b20a7b0098bae8cd9c5ccd06eec43678a10e9a3' in control_contract.PREVIOUS_MOUNT_SHA256
    source = (ROOT / 'deploy/mount_bootstrap.py').read_text()
    assert '158.188.1.200' not in source and '/home/xunjia' not in source
    assert '158.188.1.200' not in (ROOT / 'deploy/control_bootstrap.py').read_text()


# 20. Bootstrap supervisor survives a damaged journal and backs off restarts.

def test_bootstrap_reads_damaged_journal_without_crashing(tmp_path, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location('frozen_bootstrap_under_test', ROOT / 'deploy/control_bootstrap.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    journal = tmp_path / 'activation.json'
    journal.write_text('{ damaged')
    assert module.read_journal(journal) == {}
    assert 'CONTROL_ACTIVATION_JOURNAL_INVALID' in capsys.readouterr().err
    journal.write_text('{"phase": "COMMITTED"}')
    assert module.read_journal(journal) == {'phase': 'COMMITTED'}


# 9. Signed SHA256SUMS.

def signed_bundle(tmp_path, private):
    root = tmp_path / 'bundle'
    (root / 'config').mkdir(parents=True)
    (root / 'SHA256SUMS.txt').write_text('a' * 64 + '  VERSION.json\n')
    release_signature.sign_bundle(root, private)
    return root


def test_bundle_signature_verifies_with_stdlib_and_rejects_unsigned_or_tampered(tmp_path):
    _, private, public = keypair()
    root = signed_bundle(tmp_path, private)
    prefix = tmp_path / 'prefix'
    assert release_signature.check_bundle(root, prefix) == {'signature': 'unanchored'}
    anchor = prefix / release_signature.ANCHOR_FILE
    anchor.parent.mkdir(parents=True)
    anchor.write_bytes(public)
    assert release_signature.check_bundle(root, prefix)['signature'] == 'verified'
    (root / 'SHA256SUMS.txt').write_text('b' * 64 + '  VERSION.json\n')
    with pytest.raises(release_signature.SignatureError, match='BUNDLE_SIGNATURE_INVALID'):
        release_signature.check_bundle(root, prefix)
    (root / release_signature.SIGNATURE_FILE).unlink()
    with pytest.raises(release_signature.SignatureError, match='BUNDLE_SIGNATURE_REQUIRED'):
        release_signature.check_bundle(root, prefix)
    _, other_private, _ = keypair()
    release_signature.sign_bundle(root, other_private)
    with pytest.raises(release_signature.SignatureError, match='BUNDLE_SIGNATURE_INVALID'):
        release_signature.check_bundle(root, prefix)


def test_capsule_restores_bundle_signature_bound_to_its_manifest(tmp_path):
    import incremental
    record = {'sha256sums_sha256': 'f' * 64, 'signature': base64.b64encode(b'x' * 64).decode()}
    original = incremental.CAPSULE
    try:
        incremental.CAPSULE = {'manifest_sha256': 'f' * 64, 'bundle_signature': record}
        (tmp_path / 'config').mkdir()
        incremental.write_bundle_signature(tmp_path)
        assert json.loads((tmp_path / 'config/RELEASE-SIGNATURE.json').read_text()) == record
        incremental.CAPSULE = {'manifest_sha256': 'e' * 64, 'bundle_signature': record}
        (tmp_path / 'config/RELEASE-SIGNATURE.json').unlink()
        with pytest.raises(incremental.IncrementalError, match='BUNDLE_SIGNATURE_INVALID'):
            incremental.write_bundle_signature(tmp_path)
    finally:
        incremental.CAPSULE = original


# 21. Monotonic sequence and passphrase-protected signing keys.

def capsule_source(sequence=None):
    meta = {'schema': 1, 'build_id': 'b' * 64, 'baselines': {'c' * 64: 'a' * 64}}
    if sequence is not None:
        meta['release_sequence'] = sequence
    return ('CAPSULE = ' + repr(meta) + '\n').encode()


def test_release_sequence_rejects_downgrade_with_transition_rule(tmp_path):
    store = UpgradeStore(tmp_path / 'state/upgrade')
    assert check_release_sequence(store, capsule_source()) is None
    assert check_release_sequence(store, capsule_source(7)) == 7
    store.set('release_sequence', 7)
    for source, code in ((capsule_source(7), 'UPGRADE_DOWNGRADE_REJECTED'), (capsule_source(3), 'UPGRADE_DOWNGRADE_REJECTED'),
                         (capsule_source(), 'UPGRADE_SEQUENCE_REQUIRED')):
        with pytest.raises(ValueError, match=code):
            check_release_sequence(store, source)
    assert check_release_sequence(store, capsule_source(8)) == 8


def test_signed_manifest_field_set_unchanged_for_deployed_verifiers():
    _, private, public = keypair()
    blob = package.build_package(capsule_source(9), private, 'site')
    manifest, source = package.verify_package(blob, public, 'site', 'a' * 64)
    assert set(manifest) == package._FIELDS and package.capsule_sequence(source) == 9


def test_encrypted_signing_key_uses_passphrase_from_environment(monkeypatch):
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.BestAvailableEncryption(b'correct horse battery'))
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    monkeypatch.delenv(package.PASSPHRASE_ENV, raising=False)
    with pytest.raises(package.UpgradePackageError, match='PASSPHRASE_REQUIRED'):
        package.load_signing_key(pem)
    monkeypatch.setenv(package.PASSPHRASE_ENV, 'correct horse battery')
    blob = package.build_package(capsule_source(), pem, 'site', password=package.signing_passphrase(pem))
    assert package.verify_package(blob, public, 'site', 'a' * 64)[0]['site_id'] == 'site'


# 17. Midnight automatic upgrade is opt-in.

def test_midnight_upgrade_is_enabled_for_system_and_operator(tmp_path):
    store = UpgradeStore(tmp_path / 'state/upgrade')
    assert automation.schedule(store)['enabled'] is True
    store.set('schedule', {'enabled': True, 'owner': 'system'})
    assert automation.schedule(store)['enabled'] is True
    automation.migrate_schedule_defaults(store)
    assert store.get('schedule') == {'enabled': True, 'owner': 'system'}
    store.set('schedule', {'enabled': True, 'owner': 'operator'})
    automation.migrate_schedule_defaults(store)
    assert automation.schedule(store)['enabled'] is True


# 15. Retention only touches products registered inside PREFIX.

def test_retention_never_discovers_operator_paths_outside_prefix(tmp_path):
    store = SimpleNamespace(root=tmp_path / 'xunjia/state/upgrade')
    found = list(retention._discoverable(store, tmp_path / 'xunjia'))
    assert found == []
    assert not retention._in_namespace(Path('/root/Xunjia-Offline-Incremental-1.zip'), 'legacy', store, tmp_path)
    assert not retention._in_namespace(Path('/home/Xunjia-new-20261026/xunjia-update-1'), 'bundle', store, tmp_path)


# 8. Rollback is code-only and checks the declared compatible builds.

def test_rollback_refuses_previous_build_not_declared_compatible(tmp_path):
    import manager
    current = tmp_path / 'releases/new'
    (current / 'app').mkdir(parents=True)
    (current / 'app/VERSION.json').write_text(json.dumps({'build_id': 'n', 'rollback_compatible_builds': ['m']}))
    m = manager.Manager.__new__(manager.Manager)
    m.require_rollback_compatible(current, {'build_id': 'm'})
    with pytest.raises(manager.DeployError, match='ROLLBACK_BELOW_MINIMUM_VERSION'):
        m.require_rollback_compatible(current, {'build_id': 'older'})
    (current / 'app/VERSION.json').write_text(json.dumps({'build_id': 'n'}))
    m.require_rollback_compatible(current, {'build_id': 'older'})


# 11. Hash reuse and disk precheck.

def test_hash_cache_and_single_full_verification(tmp_path, monkeypatch):
    path = tmp_path / 'file'
    path.write_bytes(b'payload')
    assert sysutil.file_digest(path) == hashlib.sha256(b'payload').hexdigest()
    real_open = Path.open
    monkeypatch.setattr(Path, 'open', lambda *a, **k: pytest.fail('unchanged file hashed twice'))
    assert sysutil.file_digest(path) == hashlib.sha256(b'payload').hexdigest()
    monkeypatch.setattr(Path, 'open', real_open)
    calls = []
    sysutil.verified_once(tmp_path, lambda root: calls.append(root) or {'build_id': 'x'})
    sysutil.verified_once(tmp_path, lambda root: calls.append(root) or {'build_id': 'x'})
    assert len(calls) == 1
    os.utime(path, ns=(1, 1))
    sysutil.verified_once(tmp_path, lambda root: calls.append(root) or {'build_id': 'x'})
    assert len(calls) == 2


def test_disk_space_precheck_fails_before_staging(tmp_path):
    with pytest.raises(sysutil.DiskSpaceError, match='INSUFFICIENT_DISK_SPACE'):
        sysutil.require_free_space(tmp_path / 'not-yet', 1 << 62)
    assert not (tmp_path / 'not-yet').exists()


# 12/16/18. Log return convergence and recorded failures.

def test_log_return_arm_reports_failed_unit_start(monkeypatch, tmp_path):
    import upgrade_log_return
    monkeypatch.setattr(upgrade_log_return.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1))
    with pytest.raises(RuntimeError, match='UPGRADE_LOG_RETURN_ARM_FAILED'):
        upgrade_log_return.arm(tmp_path, tmp_path, 'a' * 32)


def test_worker_no_longer_uploads_logs_itself():
    source = (ROOT / 'deploy/remote_upgrade.py').read_text()
    assert 'upload_log' not in source and 'report_after_unlock' not in source


def test_scan_logs_records_failed_delivery_in_diagnostics(installation, monkeypatch):
    from server.upgrade_diagnostics import snapshot
    case = installation
    identity = job(case, 'failed', 'X')
    monkeypatch.setattr(automation, 'upload_log', lambda prefix, job_id: (_ for _ in ()).throw(OSError('disk')))
    automation.scan_logs(case.ctl)
    codes = [item['code'] for item in snapshot(case.store, identity)['events']]
    assert 'UPGRADE_LOG_DELIVERY_DEFERRED' in codes
