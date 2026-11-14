"""Read-only shared upgrade barriers for business and standalone control runtimes."""
from pathlib import Path
import json
import os
import sqlite3


def safe_path(path):
    path = Path(os.path.abspath(path))
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError('QUOTE_CREDENTIAL_PATH_INVALID')
    return path


def deployment_blockers(prefix):
    """Read every unresolved record; never infer old outcomes from newer jobs."""
    blockers=[]
    records = safe_path(prefix / 'deployments')
    if records.exists():
        if not records.is_dir():return [{'kind':'deployment','code':'UPGRADE_JOURNAL_INVALID'}]
        for path in sorted(records.glob('*.json')):
            try:
                safe_path(path)
                if not path.is_file() or path.stat().st_size > 1048576: raise ValueError()
                record = json.loads(path.read_text())
                if record.get('phase') not in ('COMMITTED', 'ABORTED', 'RECOVERED'):
                    blockers.append({'kind':'deployment','record':path.name,'job_id':str(record.get('upgrade_job') or ''),
                                     'code':'UPGRADE_DEPLOYMENT_UNRESOLVED'})
            except (OSError, ValueError, TypeError, AttributeError):
                blockers.append({'kind':'deployment','record':path.name,'code':'UPGRADE_JOURNAL_INVALID'})
    database = safe_path(prefix / 'state/upgrade/upgrades.db')
    if not database.exists():return blockers
    if not database.is_file():return blockers+[{'kind':'ledger','code':'UPGRADE_LEDGER_INVALID'}]
    connection = None
    try:
        connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)
        for identity,state in connection.execute("SELECT id,state FROM job WHERE state NOT IN ('succeeded','failed','empty') ORDER BY created_at,rowid"):
            blockers.append({'kind':'job','job_id':identity,'state':state,'code':'UPGRADE_JOB_UNRESOLVED'})
        for key,raw in connection.execute("SELECT key,value FROM setting WHERE key LIKE 'recovery:%' ORDER BY key"):
            recovery = json.loads(raw)
            if not isinstance(recovery, dict) or recovery.get('state') not in ('complete',):
                blockers.append({'kind':'recovery','job_id':key.removeprefix('recovery:'),'code':'UPGRADE_RECOVERY_UNRESOLVED'})
    except (sqlite3.Error, OSError, ValueError, TypeError):
        blockers.append({'kind':'ledger','code':'UPGRADE_LEDGER_INVALID'})
    finally:
        if connection is not None: connection.close()
    return blockers


