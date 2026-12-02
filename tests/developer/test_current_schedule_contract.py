"""Only an operator write changes the daily preference, including at controller startup."""
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from deploy.upgrade_daemon import create_app
from server.upgrade_automation import schedule, save_schedule
from server.upgrade_control import UpgradeStore


@pytest.fixture(autouse=True)
def controller_config(tmp_path):
    config=tmp_path/'config'
    config.mkdir()
    env=config/'xunjia.env'
    env.write_text(f'XUNJIA_STATE_DIR={tmp_path/"state"}\nXUNJIA_SSO_SECRET=synthetic\nXUNJIA_AUTH_SECRET={"s"*40}\n')
    env.chmod(0o600)


@pytest.mark.parametrize('saved', [None, {'enabled': False, 'owner': 'system'}, {'enabled': False, 'owner': 'operator'}])
def test_controller_startup_never_writes_schedule(tmp_path, monkeypatch, saved):
    store = UpgradeStore(tmp_path/'state/upgrade')
    if saved is not None:
        store.set('schedule', saved)
    # Historical metadata is inert. Existing OFF is OFF regardless of its provenance.
    marker = 'migration:schedule-default-v2'
    store.set(marker, {'reason':'automatic_upgrade_requires_operator_opt_in'})
    app = create_app(tmp_path)
    control = app.state.upgrade_control
    ticked = Event()
    monkeypatch.setattr(control, 'tick', ticked.set)
    monkeypatch.setattr(control, 'maintain', lambda: None)
    monkeypatch.setattr(control, 'resume', lambda: None)
    with TestClient(app):
        assert ticked.wait(3)
        assert schedule(store)['enabled'] is (saved is None)
    assert store.get('schedule') == saved
    with store.db() as db:
        assert [r[0] for r in db.execute('SELECT key FROM setting WHERE key LIKE ?', ('migration:schedule%',))] == [marker]


def test_explicit_schedule_write_is_the_only_record(tmp_path, monkeypatch):
    app = create_app(tmp_path, background=False)
    control = app.state.upgrade_control
    monkeypatch.setattr(control,'configured',lambda:{'operators':['operator']})
    store=control.store()
    with pytest.raises(PermissionError):
        save_schedule(control,'other',{'enabled':False})
    assert store.get('schedule') is None
    for enabled in (False, True, False):
        assert save_schedule(control,'operator',{'enabled':enabled})['enabled'] is enabled
    with store.db() as db:
        rows=[(row[0],json.loads(row[1])) for row in db.execute('SELECT key,value FROM setting')]
    assert rows == [('schedule',{'enabled':False,'owner':'operator'})]


@pytest.mark.parametrize('clock,admit,hold_maintenance', [
    ('00:00:00', False, False),
    ('18:49:59', False, False),
    ('18:50:00', False, True),
    ('18:59:59', False, True),
    ('19:00:00', True, True),
    ('19:09:59', True, True),
    ('19:10:00', False, False),
    ('23:59:59', False, False),
])
def test_shanghai_evening_admission_and_maintenance_edges(clock, admit, hold_maintenance):
    from datetime import datetime
    from server.upgrade_schedule import scheduled_day

    stamp = datetime.fromisoformat('2026-10-31T' + clock + '+08:00').timestamp()
    assert scheduled_day(stamp) == ('2026-10-31' if admit else None)
    assert scheduled_day(stamp, lead_minutes=10) == ('2026-10-31' if hold_maintenance else None)
