"""Daily admission and pre-download retry checks shared by the controller and its worker."""
from datetime import datetime
import time
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Asia/Shanghai')
SCHEDULE_HOUR = 19


def scheduled_day(now=None, *, lead_minutes=0):
    """A maintenance sweep may yield before the ten-minute admission window."""
    local = datetime.fromtimestamp(time.time() if now is None else now, ZONE)
    minutes_since_start = (local.hour - SCHEDULE_HOUR) * 60 + local.minute
    return local.date().isoformat() if -lead_minutes <= minutes_since_start < 10 else None


def schedule_settings(store):
    """No saved preference means ON. Reading a preference must never change it."""
    saved = store.get('schedule', {'enabled':True, 'owner':'system'})
    if (not isinstance(saved,dict) or type(saved.get('enabled')) is not bool
            or not isinstance(saved.get('owner'),str) or not saved['owner'].strip()):
        return None
    return saved


def automatic_allowed(store, config, owner, day):
    from .upgrade_control import is_operator
    saved = schedule_settings(store)
    return bool(scheduled_day()==day and saved and saved['enabled']
                and saved['owner']==owner and is_operator(config,owner))


def automatic_job_allowed(store, identity, config, owner):
    run = store.get('automatic:'+identity)
    if run is None:
        return True
    return (run['queue'] == config.get('queue') and run['site'] == config.get('site_id')
            and automatic_allowed(store, config, owner, run['day']))
