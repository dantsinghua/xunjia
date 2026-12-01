"""Real filesystem/SQLite regressions for configuration-neutral runtime startup."""
import fcntl
import hashlib
import json
import os
from urllib.parse import urlsplit

import pytest

from relay.gateway_paths import CONTRACT
from server.institution_runtime import InstitutionRuntime
from server.institution_settings import atomic_write
from server.institution_transition import ConfigTransition
from server.negotiation.application_store import ApplicationStore
from server.transports import TransportRouter
from tests.institution_test_support import BASE, YAML, Paths
from tests.tls_material import tls_config


def setup_config(tmp_path):
    config_dir = tmp_path / 'prefix' / 'config'
    config_dir.mkdir(parents=True)
    atomic_write(config_dir / 'auth.yaml', YAML.encode())
    config = config_dir / 'institution.json'
    atomic_write(config, json.dumps({'contract': CONTRACT, 'base_url': BASE,
        'auth_file': 'auth.yaml', **tls_config()}).encode())
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'business.db'), initialize=True)
    return store, config, tmp_path / 'state'


def snapshot(directory):
    return {str(p.relative_to(directory)): (p.read_bytes(), p.stat().st_mode, p.stat().st_ino)
            for p in directory.rglob('*') if p.is_file()}


@pytest.mark.parametrize('legacy_lock', [False, True])
def test_startup_and_same_settings_save_do_not_change_config_tree(tmp_path, legacy_lock):
    store, config, state = setup_config(tmp_path)
    if legacy_lock:
        atomic_write(config.with_name('.institution.json.transition.lock'), b'legacy retained')
    before = snapshot(config.parent)
    runtime = InstitutionRuntime(store, TransportRouter({}), config, state)
    runtime.background_enabled = False
    assert runtime.config['base_url'] == BASE
    assert snapshot(config.parent) == before
    result = runtime.settings_save('owner', {'base_url': BASE,
        'expected_revision': hashlib.sha256(config.read_bytes()).hexdigest()})
    assert result['saved'] is True
    assert snapshot(config.parent) == before
    locks = list(state.rglob('*.lock'))
    assert len(locks) == 1
    assert locks[0].stat().st_mode & 0o777 == 0o600


def test_unconfigured_startup_does_not_create_config_directory(tmp_path):
    store = ApplicationStore('sqlite:///' + str(tmp_path / 'business.db'), initialize=True)
    config = tmp_path / 'missing-config-dir' / 'institution.json'
    runtime = InstitutionRuntime(store, TransportRouter({}), config, tmp_path / 'state')
    assert not runtime.configured
    assert not config.parent.exists()


def test_state_lock_remains_exclusive_through_load(tmp_path, monkeypatch):
    store, config, state = setup_config(tmp_path)
    original = InstitutionRuntime.load
    checked = []
    def load(self):
        locks = list(state.rglob('*.lock'))
        assert len(locks) == 1
        fd = os.open(locks[0], os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checked.append(True)
            return original(self)
        finally:
            os.close(fd)
    monkeypatch.setattr(InstitutionRuntime, 'load', load)
    InstitutionRuntime(store, TransportRouter({}), config, state)
    assert checked == [True]


@pytest.mark.parametrize('committed', [False, True])
def test_old_journal_recovers_before_loading_with_state_lock(tmp_path, committed):
    store, config, state = setup_config(tmp_path)
    before = config.read_bytes()
    after = before.replace(BASE.encode(), b'https://changed.invalid')
    legacy = ConfigTransition(config, store)
    intent = legacy.prepare('owner', before, after)
    atomic_write(config, after)
    if committed:
        with store.db.transaction() as tx:
            legacy.mark_committed(tx, intent)
    runtime = InstitutionRuntime(store, TransportRouter({}), config, state)
    assert config.read_bytes() == (after if committed else before)
    assert runtime.config['base_url'] == ('https://changed.invalid' if committed else BASE)
    assert not legacy.journal.exists()
    assert not config.with_name('.institution.json.transition.lock').exists()


def test_changed_settings_candidate_uses_separate_state_lock_and_retires_binding(tmp_path, monkeypatch):
    store, config, state = setup_config(tmp_path)
    store.bind_account('owner', 'account', 'wb')
    wire = Paths()
    def synthetic_http(opener, request, *args, **kwargs):
        assert urlsplit(request.full_url).hostname.endswith('.invalid')
        return wire.open(request, kwargs.get('timeout', 15))
    monkeypatch.setattr('urllib.request.OpenerDirector.open', synthetic_http)
    runtime = InstitutionRuntime(store, TransportRouter({}), config, state)
    runtime.background_enabled = False
    result = runtime.settings_save('owner', {'base_url': 'https://changed.invalid',
        'expected_revision': hashlib.sha256(config.read_bytes()).hexdigest(), 'config_yaml':json.dumps({'key':runtime.auth.key,'sm4_key':runtime.auth.sm4_key.decode('utf8')})})
    assert result['saved'] is True
    assert runtime.config['base_url'] == 'https://changed.invalid'
    assert store.binding_for('owner') is None
    assert not list(config.parent.glob('*.transition.lock'))
    assert not list(config.parent.glob('candidate-*'))
    assert len(list(state.rglob('*.lock'))) == 2


@pytest.mark.parametrize('unsafe', ['file-mode', 'file-symlink', 'directory-mode',
    'directory-symlink', 'config-symlink', 'config-parent-symlink'])
def test_unsafe_locks_or_configuration_paths_still_block_startup(tmp_path, unsafe):
    store, config, state = setup_config(tmp_path)
    InstitutionRuntime(store, TransportRouter({}), config, state)
    lock = next(state.rglob('*.lock'))
    if unsafe == 'file-mode':
        lock.chmod(0o644)
    elif unsafe == 'file-symlink':
        lock.unlink()
        lock.symlink_to(config)
    elif unsafe == 'directory-mode':
        lock.parent.chmod(0o755)
    elif unsafe == 'directory-symlink':
        moved = lock.parent.with_name('moved-locks')
        lock.parent.rename(moved)
        lock.parent.symlink_to(moved, target_is_directory=True)
    elif unsafe == 'config-symlink':
        moved = config.with_name('moved.json')
        config.rename(moved)
        config.symlink_to(moved)
    else:
        moved = config.parent.with_name('moved-config')
        config.parent.rename(moved)
        config.parent.symlink_to(moved, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        InstitutionRuntime(store, TransportRouter({}), config, state)
