"""Fixed, standard-library control supervisor; candidate imports happen in a child."""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request

# Installed bootstrap helpers are frozen independently of control/current.
sys.path.insert(0, str(Path(__file__).resolve().parent / 'bootstrap_lib'))
from common import atomic_json, fsync_dir, safe_prefix
import mount_xunjia


def owner_identity():
    return {'pid': os.getpid(), 'start': Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
            'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def owner_alive(owner):
    try:
        if owner['boot'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip():return False
        fields = Path('/proc', str(int(owner['pid'])), 'stat').read_text().rsplit(')', 1)[1].split()
        return fields[0] != 'Z' and fields[19] == owner['start']
    except (OSError, ValueError, KeyError, TypeError):return False


def restore_routes(prefix, record):
    route = record.get('nginx')
    if route is None:return
    backup = Path(route['backup'])
    if backup.parent != prefix/'state/nginx-mount' or not re.fullmatch(r'mount-[0-9]+', backup.name):
        raise ValueError('CONTROL_NGINX_BACKUP_UNPROVEN')
    config = Path(record['config_dir'])
    if route['config_dir'] != str(config):raise ValueError('CONTROL_NGINX_CONFIG_UNPROVEN')
    binary = mount_xunjia.running_nginx(config)
    def check():
        observations={}
        for path, key in (('/', 'root_sha256'), ('/xunjia/', 'entry_sha256')):
            try:
                same=mount_xunjia.digest(mount_xunjia.http_read(path, '158.188.1.200')[1]) == route[key]
                observations[path]='unchanged' if same else 'content_changed'
            except (OSError,ValueError):
                observations[path]='unavailable'
        # The exact config bytes, nginx test and reload establish route recovery.
        # Business/South Bank HTTP readiness cannot gate control-plane startup.
        route['http_recovery']=observations
    mount_xunjia.restore_transaction(route,
        lambda op: mount_xunjia.nginx_run(binary, config/'nginx.conf', op), check)


def restore_pointer(prefix, record):
    root = prefix/'control'; current = root/'current'; installed = root/'installed.json'
    target = Path(record['target'])
    previous = Path(record['previous']) if record['previous'] else None
    for path in (target, previous):
        if path is not None and (path.resolve()!=path or path.parent!=root/'releases' or not re.fullmatch('[0-9a-f]{64}',path.name)):
            raise ValueError('CONTROL_ACTIVATION_TARGET_INVALID')
    if current.is_symlink():
        if current.resolve() not in (target,previous):raise ValueError('CONTROL_CURRENT_CHANGED_NO_OVERWRITE')
    elif current.exists() or previous is not None:raise ValueError('CONTROL_CURRENT_CHANGED_NO_OVERWRITE')
    expected={'build_id':target.name,'prefix':str(prefix),'unit':'xunjia-upgrade-control.service'}
    if installed.is_symlink() or installed.exists() and json.loads(installed.read_text()) not in (record['installed'],expected):
        raise ValueError('CONTROL_METADATA_CHANGED_NO_OVERWRITE')
    if previous:
        temporary=root/'current.bootstrap'
        if temporary.exists() or temporary.is_symlink():raise ValueError('CONTROL_BOOTSTRAP_STAGING_EXISTS')
        temporary.symlink_to(previous, target_is_directory=True);os.replace(temporary,current)
    elif current.is_symlink():current.unlink()
    if record['installed'] is None:
        if installed.exists():installed.unlink()
    else:atomic_json(installed,record['installed'])
    fsync_dir(root)


def stop_child(child):
    if child is None or child.poll() is not None:return
    child.terminate()
    try:child.wait(timeout=30)
    except subprocess.TimeoutExpired:
        child.kill();child.wait(timeout=10)  # Only this supervisor's exact owned child.


def record_failure(prefix, record):
    identity=record.get('job_id','')
    if not re.fullmatch('[0-9a-f]{32}',identity):return
    root=prefix/'state/upgrade';database=root/'upgrades.db'
    if database.is_symlink() or not database.is_file():return
    fd=os.open(root/'operation.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(sqlite3.connect(database,timeout=5)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute("UPDATE job SET state='unknown',code='CONTROL_ACTIVATION_INTERRUPTED',updated_at=? WHERE id=? AND state IN ('queued','downloading','verifying','installing')",(time.time(),identity))
    except BlockingIOError:pass
    finally:os.close(fd)


def recover_activation(prefix, record, child=None):
    root=prefix/'control'; journal=root/'activation.json'
    fd=os.open(root/'activation.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        fresh=json.loads(journal.read_text())
        if fresh.get('phase') in ('COMMITTED','ROLLED_BACK','RESTORED_PENDING_HEALTH') or owner_alive(fresh.get('owner',{})):
            return False
        try:
            restore_routes(prefix,fresh)  # Keep the serving child if routing cannot be restored.
            stop_child(child)
            restore_pointer(prefix,fresh)
            record_failure(prefix,fresh)
            phase='RESTORED_PENDING_HEALTH' if fresh['previous'] else 'ROLLED_BACK'
            atomic_json(journal,{**fresh,'phase':phase,'code':'CONTROL_ACTIVATION_INTERRUPTED',
                                 'control_health':'unverified' if fresh['previous'] else 'not_installed'})
            return True
        except Exception:
            atomic_json(journal,{**fresh,'phase':'RECOVERY_REQUIRED','code':'CONTROL_BOOTSTRAP_RECOVERY_UNCONFIRMED'})
            raise
    finally:os.close(fd)


def supervise(prefix):
    root=prefix/'control'; journal=root/'activation.json'; child=None
    try:
        while True:
            record=json.loads(journal.read_text()) if journal.exists() else {}
            pending=record and record.get('phase') not in ('COMMITTED','ROLLED_BACK','RESTORED_PENDING_HEALTH')
            if pending and not owner_alive(record.get('owner',{})):
                try:
                    if recover_activation(prefix,record,child):child=None
                except BlockingIOError:pass
                except Exception:
                    # Preserve the candidate and its diagnostic surface if safe
                    # routing recovery cannot yet be proved (e.g. nginx booting).
                    print('CONTROL_BOOTSTRAP_RECOVERY_UNCONFIRMED',file=sys.stderr,flush=True)
            if child is not None and child.poll() is not None:child=None
            current=root/'current'
            if child is None and current.is_symlink():
                runtime=current.resolve()
                if runtime.parent!=root/'releases' or not re.fullmatch('[0-9a-f]{64}',runtime.name):
                    raise ValueError('CONTROL_CURRENT_UNREVIEWED')
                child=subprocess.Popen([sys.executable,'-I','-B',str(runtime/'deploy/upgrade_daemon.py'),
                                        '--prefix',str(prefix)])
            if child is not None and record.get('phase')=='RESTORED_PENDING_HEALTH':
                try:
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open('http://127.0.0.1:18771/health',timeout=2) as response:
                        health=json.loads(response.read(16384))
                    if (health.get('service')=='xunjia-upgrade-control' and health.get('prefix')==str(prefix)
                            and health.get('build_id')==Path(record['previous']).name):
                        fd=os.open(root/'activation.lock',os.O_RDWR|os.O_NOFOLLOW)
                        try:
                            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                            fresh=json.loads(journal.read_text())
                            if (fresh.get('phase')=='RESTORED_PENDING_HEALTH' and fresh.get('target')==record['target']
                                    and fresh.get('previous')==record['previous'] and fresh.get('owner')==record.get('owner')):
                                atomic_json(journal,{**fresh,'phase':'ROLLED_BACK','control_health':'ready'})
                        finally:os.close(fd)
                except (OSError,ValueError):pass
            time.sleep(2)
    finally:stop_child(child)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--prefix',type=Path,required=True)
    def terminate(signum, frame):raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate)
    args=parser.parse_args();os.umask(0o077);supervise(safe_prefix(args.prefix))
