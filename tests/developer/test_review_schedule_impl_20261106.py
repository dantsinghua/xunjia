from server.upgrade_control import UpgradeStore
from server import upgrade_automation as automation


def test_missing_schedule_keeps_midnight_enabled_contract(tmp_path):
    store = UpgradeStore(tmp_path / 'upgrade')
    assert automation.schedule(store)['enabled'] is True


def test_migration_is_durable_and_does_not_override_explicit_disable(tmp_path):
    store = UpgradeStore(tmp_path / 'upgrade')
    automation.migrate_schedule_defaults(store)
    assert store.get('schedule')['enabled'] is True
    audit = store.get('migration:schedule-default-v1')
    assert audit['applied'] is True
    store.set('schedule', {'enabled': False, 'owner': 'alice'})
    automation.migrate_schedule_defaults(store)
    assert store.get('schedule') == {'enabled': False, 'owner': 'alice'}
    assert store.get('migration:schedule-default-v1') == audit


def test_explicit_disable_before_migration_is_preserved(tmp_path):
    store = UpgradeStore(tmp_path / 'upgrade')
    store.set('schedule', {'enabled': False, 'owner': 'bob'})
    automation.migrate_schedule_defaults(store)
    assert automation.schedule(store)['enabled'] is False
    assert store.get('schedule')['owner'] == 'bob'
