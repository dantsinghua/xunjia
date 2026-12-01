"""Daily admission and pre-download retry checks shared by the controller and its worker."""
from datetime import datetime
import time
from zoneinfo import ZoneInfo

ZONE = ZoneInfo('Asia/Shanghai')


def midnight_day(now=None):
    local = datetime.fromtimestamp(time.time() if now is None else now, ZONE)
    return local.date().isoformat() if local.hour == 0 and local.minute < 10 else None


def automatic_allowed(store, config, owner, day):
    from .upgrade_control import is_operator
    from .upgrade_automation import schedule_settings, SYSTEM_OWNER
    saved = schedule_settings(store)
    return (midnight_day() == day and isinstance(saved,dict) and saved.get('enabled') is True
            and saved.get('owner',SYSTEM_OWNER) == owner and is_operator(config, owner))


def automatic_job_allowed(store, identity, config, owner):
    run = store.get('automatic:'+identity)
    if run is None:
        return True
    return (run['queue'] == config.get('queue') and run['site'] == config.get('site_id')
            and automatic_allowed(store, config, owner, run['day']))
