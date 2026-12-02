from server.upgrade_control import UpgradeStore
from server import upgrade_automation as automation


def test_missing_schedule_means_evening_upgrade_enabled(tmp_path):
    store = UpgradeStore(tmp_path / 'upgrade')
    assert automation.schedule(store)['enabled'] is True


def test_startup_policy_has_no_migration_side_effects(tmp_path):
    store=UpgradeStore(tmp_path/"upgrade")
    assert automation.schedule(store)["enabled"]
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM setting").fetchone()[0]==0
    saved={"enabled":False,"owner":"operator"}
    store.set("schedule",saved)
    for _ in range(2):
        assert automation.schedule(store)["enabled"] is False
        assert store.get("schedule")==saved


def test_persisted_off_is_preserved_across_reopen(tmp_path):
    path=tmp_path/"upgrade"
    saved={"enabled":False,"owner":"system"}
    UpgradeStore(path).set("schedule",saved)
    again=UpgradeStore(path)
    assert automation.schedule(again)["enabled"] is False
    assert again.get("schedule")==saved
