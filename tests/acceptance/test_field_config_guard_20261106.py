"""Independent offline field-regression gates: real config, locks and fingerprints."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from deploy.common import config_fingerprint
from relay.gateway_paths import CONTRACT
from server.institution_runtime import InstitutionRuntime
from server.institution_settings import atomic_write
from server.institution_transition import ConfigTransition
from server.negotiation.application_store import ApplicationStore
from server.transports import TransportRouter
from server.upgrade_control import UpgradeStore
from server.upgrade_diagnostics import log_text
from tests.institution_test_support import YAML, BASE
from tests.tls_material import tls_config
from tests.release.test_incremental_capsule import case, installed, FakeManager, set_fixture_control


def snapshot(root):
    return {p.relative_to(root).as_posix():
            (stat.S_IMODE(p.lstat().st_mode),
             os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
            for p in root.rglob('*')}


def runtime_case(root):
    config = root / 'config/institution.json'
    config.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(root / 'config/auth.yaml', YAML.encode())
    atomic_write(config, json.dumps({'contract': CONTRACT, 'base_url': BASE,
        'auth_file': 'auth.yaml', **tls_config()}).encode())
    state = root / 'state'
    state.mkdir(exist_ok=True)
    store = ApplicationStore('sqlite:///' + str(state / 'business.db'), initialize=True)
    return SimpleNamespace(config=config, state=state, store=store,
        construct=lambda: InstitutionRuntime(store, TransportRouter({}), config, state))


@pytest.mark.parametrize('legacy_lock', [False, True])
def test_first_and_repeated_runtime_load_preserve_config_bytes_modes_and_paths(tmp_path, legacy_lock):
    site = runtime_case(tmp_path)
    legacy = site.config.with_name('.' + site.config.name + '.transition.lock')
    if legacy_lock:
        atomic_write(legacy, b'')
    before, fingerprint = snapshot(tmp_path / 'config'), config_fingerprint(tmp_path / 'config')
    for _ in range(2):
        runtime = site.construct()
        assert runtime.configured and runtime.config['base_url'] == BASE
        assert snapshot(tmp_path / 'config') == before
        assert config_fingerprint(tmp_path / 'config') == fingerprint
    assert legacy.exists() is legacy_lock


def test_constructor_holds_real_private_lock_in_state_through_real_load(tmp_path, monkeypatch):
    site = runtime_case(tmp_path)
    original_flock, original_load = fcntl.flock, InstitutionRuntime.load
    held, checked = [], []
    def flock(fd, operation):
        result = original_flock(fd, operation)
        if operation == fcntl.LOCK_EX:
            held.append(Path(os.readlink('/proc/self/fd/' + str(fd))))
        return result
    def load(runtime):
        assert held, 'Constructor must acquire an actual interprocess lock before load'
        lock = held[-1]
        assert lock.is_relative_to(site.state), 'Startup lock belongs in runtime state, outside protected config'
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        with lock.open('rb') as other:
            with pytest.raises(BlockingIOError):
                original_flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked.append(lock)
        return original_load(runtime)
    monkeypatch.setattr(fcntl, 'flock', flock)
    monkeypatch.setattr(InstitutionRuntime, 'load', load)
    assert site.construct().configured
    assert len(checked) == 1


@pytest.mark.parametrize('committed', [False, True])
def test_existing_pending_journal_recovers_real_durable_fence_before_load(tmp_path, committed):
    site = runtime_case(tmp_path)
    before = site.config.read_bytes()
    after = before.replace(BASE.encode(), b'https://recovered.invalid')
    transition = ConfigTransition(site.config, site.store)
    value = transition.prepare('synthetic-owner', before, after)
    atomic_write(site.config, after)
    if committed:
        with site.store.db.transaction() as tx:
            transition.mark_committed(tx, value)
    runtime = site.construct()
    selected = after if committed else before
    assert site.config.read_bytes() == selected
    assert runtime.applied_revision == hashlib.sha256(selected).hexdigest()
    assert not transition.journal.exists()
    stable = snapshot(tmp_path / 'config')
    site.construct()
    assert snapshot(tmp_path / 'config') == stable


@pytest.mark.parametrize('link_kind', ['config', 'journal', 'state-lock'])
def test_malicious_symlink_refuses_without_touching_target(tmp_path, monkeypatch, link_kind):
    site = runtime_case(tmp_path)
    victim = tmp_path / 'victim'
    atomic_write(victim, site.config.read_bytes())
    if link_kind == 'config':
        site.config.unlink()
        site.config.symlink_to(victim)
    elif link_kind == 'journal':
        ConfigTransition(site.config, site.store).journal.symlink_to(victim)
    else:
        paths = []
        original = fcntl.flock
        def observe(fd, operation):
            result = original(fd, operation)
            if operation == fcntl.LOCK_EX:
                paths.append(Path(os.readlink('/proc/self/fd/' + str(fd))))
            return result
        monkeypatch.setattr(fcntl, 'flock', observe)
        site.construct()
        assert paths and paths[0].is_relative_to(site.state)
        paths[0].unlink()
        paths[0].symlink_to(victim)
    before = victim.read_bytes(), victim.stat().st_mode
    with pytest.raises((ValueError, OSError)):
        site.construct()
    assert (victim.read_bytes(), victim.stat().st_mode) == before


@pytest.mark.parametrize('change', ['content', 'mode', 'added', 'removed'])
def test_real_operator_changes_are_never_hidden_by_fingerprint_exclusions(tmp_path, change):
    site = runtime_case(tmp_path)
    site.construct()
    before = config_fingerprint(tmp_path / 'config')
    if change == 'content':
        atomic_write(site.config, site.config.read_bytes() + b'\n')
    elif change == 'mode':
        site.config.chmod(0o400)
    elif change == 'added':
        atomic_write(tmp_path / 'config/operator-note', b'synthetic-private-value')
    else:
        site.config.unlink()
    assert config_fingerprint(tmp_path / 'config') != before


@pytest.mark.parametrize('apply', [False, True])
@pytest.mark.parametrize('journal_kind', ['pending', 'symlink'])
@pytest.mark.parametrize('config_location', ['explicit-config', 'default-state'])
def test_incremental_preflight_refuses_pending_institution_journal_without_mutation(case, apply, journal_kind, config_location):
    bundle, prefix, nginx = installed(case)
    site = runtime_case(prefix)
    if config_location == 'default-state':
        site.config = site.state / 'institution-connection.json'
        atomic_write(site.config, b'{"synthetic":"pending transition only"}')
        atomic_write(prefix / 'config/xunjia.env', ('XUNJIA_STATE_DIR=' + str(site.state) + '\n').encode())
    else:
        atomic_write(prefix / 'config/xunjia.env',
            ('XUNJIA_INSTITUTION_CONFIG=' + str(site.config) + '\n').encode())
    journal = ConfigTransition(site.config, site.store).journal
    if journal_kind == 'pending':
        ConfigTransition(site.config, site.store).prepare('synthetic-owner', site.config.read_bytes(), site.config.read_bytes())
    else:
        journal.symlink_to(prefix / 'config/auth.yaml')
    before = snapshot(prefix)
    ctl = FakeManager(bundle, prefix)
    with pytest.raises(case.module.IncrementalError, match='INSTITUTION_CONFIG_RECOVERY'):
        case.module.deploy(bundle, prefix, apply=apply, manager_factory=lambda *_: ctl,
                           mount_function=lambda: {}, nginx_config=nginx)
    assert snapshot(prefix) == before, 'Preflight cannot recover a journal or create a lock'
    assert not {'install', 'rollback'}.intersection(ctl.calls)


def _public_log(prefix, raw):
    store = UpgradeStore(prefix / 'state/upgrade')
    job = 'a' * 32
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (job, 'failed', 'synthetic-owner', 1, 1))
    folder = store.root / 'jobs' / job
    folder.mkdir(parents=True)
    atomic_write(folder / 'apply.log', raw.encode())
    return log_text(store, job)


@pytest.mark.parametrize('change', ['content', 'mode', 'added', 'removed'])
def test_real_config_change_reports_safe_path_and_category_before_rollback(case, capsys, change, monkeypatch):
    set_fixture_control(monkeypatch)
    bundle, prefix, nginx = installed(case)
    ctl = FakeManager(bundle, prefix)
    path = prefix / 'config/operator.json'
    secret = 'synthetic-field-secret-never-publish'
    original = ('{"credential":"' + secret + '"}').encode()
    if change != 'added':
        atomic_write(path, original)
    fingerprint = config_fingerprint(prefix / 'config')
    install, rollback = ctl.install, ctl.rollback
    def mutate():
        result = install()
        if change == 'content': atomic_write(path, original + b'\n')
        elif change == 'mode': path.chmod(0o400)
        elif change == 'added': atomic_write(path, original)
        else: path.unlink()
        return result
    observed = []
    def restore():
        captured = capsys.readouterr()
        observed.append(captured.out + captured.err)
        if change == 'added': path.unlink()
        else: atomic_write(path, original)
        return rollback()
    ctl.install, ctl.rollback = mutate, restore
    with pytest.raises(case.module.IncrementalError, match='CONFIG_CHANGED_DURING_UPGRADE'):
        case.module.deploy(bundle, prefix, apply=True, manager_factory=lambda *_: ctl,
                           mount_function=lambda: {}, nginx_config=nginx)
    assert ctl.calls == ['preflight', 'install', 'rollback']
    assert config_fingerprint(prefix / 'config') == fingerprint
    assert len(observed) == 1
    rows = [json.loads(line) for line in observed[0].splitlines() if line.startswith('{')]
    assert rows, 'Safe difference must be emitted before rollback can erase the evidence'
    expected = {'path': 'operator.json',
                'change': change if change in ('added', 'removed') else 'changed',
                'fields': ['permissions' if change == 'mode' else 'content']}
    evidence = next(row for row in rows if row.get('code') == 'CONFIG_CHANGED_DURING_UPGRADE')
    entries = evidence['config_changes']['entries']
    assert len(entries) == 1
    assert entries[0]['path'] == expected['path'] and entries[0]['change'] == expected['change']
    if change in ('mode', 'content'):
        assert entries[0]['fields'] == expected['fields']
    assert set(entries[0]) <= {'path', 'change', 'fields'}
    assert evidence['config_changes']['total'] == 1 and evidence['config_changes']['omitted'] == 0
    raw = json.dumps(rows)
    assert 'operator.json' in raw
    assert 'CONFIG_CHANGED_DURING_UPGRADE' in raw
    assert secret not in raw and str(prefix) not in raw
    assert hashlib.sha256(original).hexdigest() not in raw
    public = _public_log(prefix, observed[0])
    assert 'operator.json' in public and expected['change'] in public
    if change in ('mode', 'content'):
        assert expected['fields'][0] in public
    assert 'CONFIG_CHANGED_DURING_UPGRADE' in public
    assert secret not in public and str(prefix) not in public
    assert hashlib.sha256(original).hexdigest() not in public


@pytest.mark.parametrize('code', ['CONFIG_CHANGED_DURING_CHECK', 'CONFIG_CHANGED_BEFORE_MIGRATION',
    'CONFIG_CHANGED_BEFORE_QA_MIGRATION', 'CONFIG_CHANGED_DURING_UPGRADE'])
def test_public_log_preserves_fixed_config_failure_codes(tmp_path, code):
    public = _public_log(tmp_path, json.dumps({'code': code, 'phase': 'installing'}) + '\n')
    assert code in public


@pytest.mark.parametrize('unsafe', ['/absolute/secret', '../secret', 'dir/../secret',
    'dir\\secret', 'dir/secret\nforged', 'dir/secret\x00'])
def test_public_config_diagnostic_rejects_unsafe_paths(tmp_path, unsafe):
    row = {'code': 'CONFIG_CHANGED_DURING_UPGRADE', 'phase': 'checking',
           'config_changes': {'entries': [{'path': unsafe, 'change': 'added', 'fields': []}],
                              'total': 1, 'omitted': 0}}
    public = _public_log(tmp_path, json.dumps(row) + '\n')
    assert unsafe not in public and json.dumps(unsafe)[1:-1] not in public
    assert 'CONFIG_CHANGED_DURING_UPGRADE' in public


def test_public_config_diagnostic_strips_unapproved_values_and_hashes(tmp_path):
    secret, digest = 'synthetic-secret-config-diff-value', '1234abcd' * 8
    row = {'code': 'CONFIG_CHANGED_DURING_UPGRADE', 'phase': 'checking',
           'config_changes': {'entries': [{'path': 'operator.json', 'change': 'changed',
               'fields': ['content'], 'before': secret, 'after_sha256': digest,
               'link': '/private/' + secret}], 'total': 1, 'omitted': 0}}
    public = _public_log(tmp_path, json.dumps(row) + '\n')
    assert secret not in public and digest not in public
    assert 'CONFIG_CHANGED_DURING_UPGRADE' in public


@pytest.mark.parametrize('legacy_lock', [False, True])
def test_upgrade_with_real_runtime_constructor_preserves_config_and_does_not_rollback(case, legacy_lock, monkeypatch):
    set_fixture_control(monkeypatch)
    bundle, prefix, nginx = installed(case)
    site = runtime_case(prefix)
    if legacy_lock:
        atomic_write(site.config.with_name('.' + site.config.name + '.transition.lock'), b'')
    before, fingerprint = snapshot(prefix / 'config'), config_fingerprint(prefix / 'config')
    ctl = FakeManager(bundle, prefix)
    install = ctl.install
    def startup():
        assert site.construct().configured
        return install()
    ctl.install = startup
    result = case.module.deploy(bundle, prefix, apply=True, manager_factory=lambda *_: ctl,
                               mount_function=lambda: {}, nginx_config=nginx)
    assert result['status'] == 'UPGRADE_APPLIED_LOCAL_CHECKS_PASSED'
    assert ctl.calls == ['preflight', 'install']
    assert snapshot(prefix / 'config') == before
    assert config_fingerprint(prefix / 'config') == fingerprint


def test_config_difference_is_bounded_with_exact_omitted_count(case, capsys, monkeypatch):
    set_fixture_control(monkeypatch)
    bundle, prefix, nginx = installed(case)
    ctl = FakeManager(bundle, prefix)
    install = ctl.install
    def add_files():
        for number in range(55):
            atomic_write(prefix / 'config' / ('operator-%02d.json' % number), b'private-synthetic-value')
        return install()
    ctl.install = add_files
    with pytest.raises(case.module.IncrementalError, match='CONFIG_CHANGED_DURING_UPGRADE'):
        case.module.deploy(bundle, prefix, apply=True, manager_factory=lambda *_: ctl,
                           mount_function=lambda: {}, nginx_config=nginx)
    captured = capsys.readouterr()
    rows = [json.loads(line) for line in (captured.out + captured.err).splitlines() if line.startswith('{')]
    assert rows, 'Config guard must retain a bounded structural diagnostic'
    delta = next(row['config_changes'] for row in rows if 'config_changes' in row)
    assert delta['total'] == 55 and delta['omitted'] == 5 and len(delta['entries']) == 50
    assert all(row['change'] == 'added' for row in delta['entries'])
    assert 'private-synthetic-value' not in json.dumps(delta)


def test_changed_config_symlink_diagnostic_never_exposes_link_target(case, capsys, monkeypatch):
    set_fixture_control(monkeypatch)
    bundle, prefix, nginx = installed(case)
    path = prefix / 'config/operator-link'
    old_target, new_target = '/synthetic-private-old/secret.pem', '/synthetic-private-new/secret.pem'
    path.symlink_to(old_target)
    ctl = FakeManager(bundle, prefix)
    install = ctl.install
    def change_target():
        path.unlink()
        path.symlink_to(new_target)
        return install()
    ctl.install = change_target
    with pytest.raises(case.module.IncrementalError, match='CONFIG_CHANGED_DURING_UPGRADE'):
        case.module.deploy(bundle, prefix, apply=True, manager_factory=lambda *_: ctl,
                           mount_function=lambda: {}, nginx_config=nginx)
    captured = capsys.readouterr()
    raw = captured.out + captured.err
    rows = [json.loads(line) for line in raw.splitlines() if line.startswith('{')]
    assert rows
    delta = next(row['config_changes'] for row in rows if 'config_changes' in row)
    assert delta['entries'] == [{'path': 'operator-link', 'change': 'changed', 'fields': ['link']}]
    assert old_target not in raw and new_target not in raw
    public = _public_log(prefix, raw)
    assert 'operator-link' in public and 'link' in public
    assert old_target not in public and new_target not in public
