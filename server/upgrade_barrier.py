"""Read-only shared upgrade barriers for business and standalone control runtimes."""
from pathlib import Path
import json
import os
import sqlite3
import time


def safe_path(path):
    path = Path(os.path.abspath(path))
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError('QUOTE_CREDENTIAL_PATH_INVALID')
    return path


def _journal_paths(root, deadline):
    if deadline is None:
        yield from sorted(root.glob('*.json'))
    else:
        with os.scandir(root) as entries:
            for entry in entries:
                if time.monotonic()>=deadline:raise TimeoutError('RETENTION_SCAN_BUDGET')
                if entry.name.endswith('.json'):yield root/entry.name


def _journal_stamp(path):
    metadata=path.lstat()
    return (metadata.st_dev,metadata.st_ino,metadata.st_mode,metadata.st_size,
            metadata.st_ctime_ns,metadata.st_mtime_ns)


def journal_snapshot(prefix):
    """Read historical JSON outside admission locks. A changing file cannot be certified."""
    records = safe_path(prefix / 'deployments')
    seen={}
    blockers=[]
    if records.exists():
        if not records.is_dir():return seen,[{'kind':'deployment','code':'UPGRADE_JOURNAL_INVALID'}]
        for path in _journal_paths(records,None):
            try:
                safe_path(path)
                before=_journal_stamp(path)
                if not path.is_file() or path.stat().st_size > 1048576: raise ValueError()
                record = json.loads(path.read_text())
                if _journal_stamp(path)!=before:raise ValueError()
                seen[path.name]=before
                if record.get('phase') not in ('COMMITTED', 'ABORTED', 'RECOVERED'):
                    blockers.append({'kind':'deployment','record':path.name,'job_id':str(record.get('upgrade_job') or ''),
                                     'code':'UPGRADE_DEPLOYMENT_UNRESOLVED'})
            except (OSError, ValueError, TypeError, AttributeError):
                blockers.append({'kind':'deployment','record':path.name,'code':'UPGRADE_JOURNAL_INVALID'})
    return seen,blockers


def deployment_blockers(prefix, *, deadline=None, journal=None):
    """Read every unresolved record; never infer old outcomes from newer jobs."""
    if journal is None:
        _,blockers=journal_snapshot(prefix)
    else:
        known,prior=journal
        blockers=list(prior)
        records=safe_path(prefix/'deployments')
        try:
            actual={p.name:_journal_stamp(p) for p in _journal_paths(records,deadline)} if records.exists() else {}
            if actual!=known:raise ValueError('JOURNAL_CHANGED')
        except TimeoutError:raise
        except (OSError,ValueError):
            blockers.append({'kind':'deployment','code':'UPGRADE_JOURNAL_CHANGED'})
    database = safe_path(prefix / 'state/upgrade/upgrades.db')
    if not database.exists():return blockers
    if not database.is_file():return blockers+[{'kind':'ledger','code':'UPGRADE_LEDGER_INVALID'}]
    connection = None
    try:
        connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)
        if deadline is not None:
            connection.set_progress_handler(lambda: int(time.monotonic()>=deadline),1000)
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
