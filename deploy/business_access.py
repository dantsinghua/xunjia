"""Provision the dedicated, unprivileged business service on managed Linux installations."""
import argparse
import fcntl
import grp
import json
import os
from pathlib import Path
from contextlib import contextmanager
import pwd
import re
import shutil
import stat
import subprocess
import tempfile

ACCOUNT = 'xunjia'
PROTECTED_CONFIG = {'xunjia.env', 'release-signing.pub', 'upgrade-channel.json',
                    'RELEASE-SIGNATURE.json'}
PROTECTED_STATE = ('upgrade', 'quarantine', 'nginx-mount')


def account(*, create=False):
    try:
        user = pwd.getpwnam(ACCOUNT)
    except KeyError:
        if not create:
            raise ValueError('BUSINESS_SERVICE_ACCOUNT_REQUIRED') from None
        subprocess.run(['/usr/sbin/useradd', '--system', '--user-group', '--no-create-home',
                        '--home-dir', '/nonexistent', '--shell', '/usr/sbin/nologin', ACCOUNT], check=True)
        user = pwd.getpwnam(ACCOUNT)
    group = grp.getgrnam(ACCOUNT)
    if (user.pw_uid == 0 or group.gr_gid == 0 or user.pw_gid != group.gr_gid
            or Path(user.pw_shell).name not in ('nologin', 'false')
            or set(group.gr_mem) - {ACCOUNT}
            or any(p.pw_gid == group.gr_gid and p.pw_name != ACCOUNT for p in pwd.getpwall())):
        raise ValueError('BUSINESS_SERVICE_ACCOUNT_CONFLICT')
    return user.pw_uid, group.gr_gid


@contextmanager
def _secure_fd(path):
    """Open an existing object from a fixed directory chain without following any link."""
    if not path.is_absolute() or '..' in path.parts or len(path.parts)<2:
        raise ValueError('BUSINESS_SERVICE_PATH_UNSAFE')
    flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_DIRECTORY
    directory=os.open('/',flags)
    try:
        for part in path.parts[1:-1]:
            nxt=os.open(part,flags,dir_fd=directory)
            os.close(directory)
            directory=nxt
        fd=os.open(path.name,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=directory)
        try:
            yield fd,os.fstat(fd)
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def protected_dir(path, gid, mode, *, keep_group_read=False):
    path.mkdir(mode=0o700, exist_ok=True)
    with _secure_fd(path) as (fd,info):
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0:
            raise ValueError('BUSINESS_SERVICE_PATH_UNSAFE')
        # The still-running release and its rollback may require this existing prefix grant.
        if keep_group_read and info.st_gid==gid and stat.S_IMODE(info.st_mode)==(mode | 0o040):
            mode |= 0o040
        os.fchown(fd,-1,gid)
        os.fchmod(fd,mode)


def grant_code(path, gid):
    """Grant the group read/traverse on root-owned immutable runtime files only."""
    linked={}
    for directory, _, names in os.walk(path):
        for name in names:
            entry=(Path(directory)/name).lstat()
            if stat.S_ISREG(entry.st_mode) and entry.st_nlink>1:
                key=(entry.st_dev,entry.st_ino,entry.st_nlink)
                linked[key]=linked.get(key,0)+1
    if any(key[2]!=count for key,count in linked.items()):
        raise ValueError('BUSINESS_RELEASE_EXTERNAL_HARDLINK')
    for directory, _, names in os.walk(path):
        for p in (Path(directory), *(Path(directory)/n for n in names)):
            info = p.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            if info.st_uid != 0 or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError('BUSINESS_RELEASE_OWNER_UNSAFE')
            os.chown(p,-1,gid)
            p.chmod((info.st_mode & 0o705) | (0o50 if info.st_mode & 0o100 else 0o40))


def grant_config(config, uid, gid):
    # Sticky parent permits atomic UI writes without allowing an app to rename
    # or replace any root-owned control settings, trust anchors, or site env.
    from common import effective_env, read_env
    prefix=config.parent
    values=effective_env(read_env(config/'xunjia.env'),prefix,prefix/'app')
    protected_dir(config, gid, 0o1770)
    editable={'qa-workflow.json','dify-workflows.json','.dify-workflows.lock','.qa-workflow.lock'}
    files={config/n for n in editable}
    for key in ('XUNJIA_AGGREGATION_PROFILE','XUNJIA_REFERENCE_CONFIG','QB_DICTIONARY_CONFIG','XUNJIA_QT_CONFIG'):
        if values.get(key):
            files.add(Path(values[key]))
    files.update(institution_files(prefix,values))
    # Some non-secret public templates are read directly by runtime checks.
    files.update(config.glob('*.example*'))
    trees={config/'innodealing',config/'qtrade'}
    if values.get('QB_CONFIG_DIR'):trees.add(Path(values['QB_CONFIG_DIR']))
    if values.get('XUNJIA_QT_CONFIG'):trees.add(Path(values['XUNJIA_QT_CONFIG']).parent)
    for p in config.rglob('*'):
        if p.relative_to(config).parts[0] in PROTECTED_CONFIG or p.is_symlink():
            continue
        if p in files or any(tree!=config and tree.is_relative_to(config) and p.is_relative_to(tree) for tree in trees):
            if p.is_file() or p.is_dir():
                _transfer(p,uid,gid)
        elif p.is_dir() and any(f.is_relative_to(p) for f in files):
            protected_dir(p,gid,0o710)


def _transfer(path, uid, gid):
    """Only regular, singly linked state files and real directories may change owners."""
    with _secure_fd(path) as (fd,info):
        if (info.st_uid not in (0,uid)
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink==1)):
            raise ValueError('BUSINESS_STATE_PATH_UNSAFE')
        os.fchown(fd,uid,gid)


def institution_files(prefix, values):
    """Identify exact business credentials before stopping, never re-own arbitrary paths."""
    config=prefix/'config';state=prefix/'state'
    path=Path(values.get('XUNJIA_INSTITUTION_CONFIG') or state/'institution-connection.json')
    def check(p):
        if (p.resolve()!=p or not any(p!=folder and p.is_relative_to(folder) for folder in (config,state))
                or p.is_relative_to(config) and p.relative_to(config).parts[0] in PROTECTED_CONFIG
                or p.is_relative_to(state) and p.relative_to(state).parts[0] in (*PROTECTED_STATE,'auth')):
            raise ValueError('BUSINESS_INSTITUTION_PATH_UNSAFE')
    check(path)
    if not path.exists() and not values.get('XUNJIA_INSTITUTION_CONFIG'):
        return
    if not path.is_file() or path.stat().st_size>65536:
        raise ValueError('BUSINESS_INSTITUTION_CONFIG_UNAVAILABLE')
    data=json.loads(path.read_bytes())
    yield path
    shared=data.get('directory_state_dir')
    if shared:
        directory=Path(shared)
        if not directory.is_absolute():directory=path.parent/directory
        # This may be shared with another application. Its owner must grant
        # the business UID access; never chown a shared or unknown directory.
        if directory.resolve()!=directory or not directory.is_dir():
            raise ValueError('SHARED_INSTITUTION_DIRECTORY_UNAVAILABLE')
        _require_existing_access(directory,'rwx')
    for key in ('auth_file','ca_file','client_cert_file','client_key_file'):
        if not data.get(key):
            continue
        item=Path(data[key])
        if not item.is_absolute():item=path.parent/item
        if not item.is_relative_to(config) and not item.is_relative_to(state):
            if not item.is_absolute() or not item.is_file():
                raise ValueError('BUSINESS_EXTERNAL_CREDENTIAL_UNAVAILABLE')
            _require_existing_access(item,'r')
            continue
        check(item)
        if not item.is_file() or item.stat().st_nlink!=1:
            raise ValueError('BUSINESS_INSTITUTION_CREDENTIAL_UNSAFE')
        yield item


def _require_existing_access(path, permissions):
    command=('import os,sys; flags={"r":os.R_OK,"w":os.W_OK,"x":os.X_OK}; '
             'sys.exit(0 if os.access(sys.argv[1],sum(flags[k] for k in sys.argv[2])) else 1)')
    if subprocess.run(['/usr/sbin/runuser','-u',ACCOUNT,'--','/usr/bin/python3','-I','-B','-c',
                       command,str(path),permissions],stdin=subprocess.DEVNULL).returncode:
        raise ValueError('BUSINESS_EXTERNAL_PATH_PERMISSION_REQUIRED')


def migrate_state(prefix, values, uid, gid):
    state=prefix/'state'
    if Path(values['XUNJIA_STATE_DIR'])!=state:
        raise ValueError('BUSINESS_STATE_MIGRATION_OUTSIDE_PREFIX')
    for name in ('auth','quote','qt-fix','institution-path-v1'):
        root=state/name
        if os.path.lexists(root):
            if root.resolve()!=root or not root.is_dir():
                raise ValueError('BUSINESS_STATE_PATH_UNSAFE')
            for item in root.rglob('*'):
                _transfer(item,uid,gid)
            _transfer(root,uid,gid)
    for path in institution_files(prefix,values):
        if path.is_relative_to(state):
            for directory in reversed(path.parents):
                if directory!=state and directory.is_relative_to(state):
                    _transfer(directory,uid,gid)
            _transfer(path,uid,gid)
    databases={state/name for name in ('qa-history.db','qa-workflow.sqlite3','qt-dialogues.sqlite')}
    cache=values.get('XUNJIA_QUOTE_CACHE')
    if cache:
        cache=Path(cache)
        if (cache.resolve()!=cache or not cache.is_relative_to(state) or cache==state
                or cache.relative_to(state).parts[0] in (*PROTECTED_STATE,'auth')):
            raise ValueError('BUSINESS_QUOTE_CACHE_MIGRATION_UNSAFE')
        databases.add(cache)
        if cache.parent!=state:
            cache.parent.mkdir(parents=True,exist_ok=True)
            _transfer(cache.parent,uid,gid)
    for db in databases:
        for suffix in ('','-wal','-shm','-journal'):
            file=db.with_name(db.name+suffix)
            if os.path.lexists(file):
                _transfer(file,uid,gid)


def prepare(prefix, release, *, fresh):
    uid, gid = account()
    protected_dir(prefix, gid, 0o710, keep_group_read=True)
    protected_dir(prefix/'.business',gid,0o710)
    protected_dir(prefix/'releases',gid,0o710)
    grant_code(release, gid)
    if (prefix/'python').is_dir():
        grant_code(prefix/'python', gid)
    if fresh:
        grant_config(prefix/'config',uid,gid)
        state=prefix/'state'
        protected_dir(state,gid,0o1770)
        for name in PROTECTED_STATE:
            protected_dir(state/name,0,0o700)
        path=state/'auth'
        path.mkdir(mode=0o700,exist_ok=True)
        with _secure_fd(path) as (fd,info):
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0,uid):
                raise ValueError('BUSINESS_STATE_PATH_UNSAFE')
            os.fchown(fd,uid,gid)
            os.fchmod(fd,0o700)
        from common import effective_env, read_env
        values=effective_env(read_env(prefix/'config/xunjia.env'),prefix,release/'app')
        migrate_state(prefix, values, uid, gid)
    else:
        # commit_config may reassert the original private directory mode.
        protected_dir(prefix/'config',gid,0o1770)


def recover_business_quote(prefix, release, folder, state):
    """The supervisor retains the deployment lock; its child may access only business-owned state."""
    from common import DeployError
    uid, gid = account()
    if release.resolve() != release or release.parent != prefix/'releases':
        raise DeployError('QUOTE_RECOVERY_RELEASE_UNAVAILABLE')
    runner = Path(__file__).with_name('quote_recovery_runner.py')
    command = ['/usr/sbin/runuser', '-u', ACCOUNT, '--', str(release/'venv/bin/python'),
               '-I', '-S', '-B', '-', str(release/'app'), str(uid), str(gid), str(folder), str(state)]
    env = {'PATH': '/usr/bin:/bin', 'XUNJIA_PREFIX': str(prefix)}
    with runner.open('rb') as program:
        result = subprocess.run(command, stdin=program, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=60, env=env)
    try:
        value = json.loads(result.stdout) if len(result.stdout) <= 1024 else {}
    except (ValueError, UnicodeError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    if (result.returncode == 0 and set(value) == {'recovered', 'phase', 'revision'}
            and type(value['recovered']) is bool and value['phase'] in ('none', 'PREPARED', 'COMMITTED')
            and isinstance(value['revision'], str) and re.fullmatch('[0-9a-f]{32}', value['revision'])):
        return value
    cause = value.get('cause')
    if isinstance(cause, str) and re.fullmatch('QUOTE_[A-Z0-9_]{1,80}', cause):
        raise DeployError(cause)
    raise DeployError('QUOTE_RECOVERY_CHILD_FAILED')


def previous_auth_files(prefix):
    """Read the offline-migration inputs under the exact lock used by both serving versions."""
    source=Path(prefix)/'state/auth'
    names=('session-ledger.lock','session-ledger.json','session-ledger.mirror','session-ledger.head')
    with _secure_fd(source) as (directory,owner):
        if not stat.S_ISDIR(owner.st_mode) or stat.S_IMODE(owner.st_mode)!=0o700:
            raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED')
        with _secure_fd(source/names[0]) as (lock,_):
            try:fcntl.flock(lock,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError:raise ValueError('AUTH_LEDGER_MIGRATION_BUSY') from None
            files={}
            for name in names:
                try:fd=os.open(name,os.O_NOFOLLOW|os.O_RDONLY|os.O_NONBLOCK,dir_fd=directory)
                except FileNotFoundError:
                    if name in names[:2]:raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED') from None
                    continue
                with os.fdopen(fd,'rb') as f:
                    st=os.fstat(fd)
                    if (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=owner.st_uid
                            or stat.S_IMODE(st.st_mode)!=0o600):
                        raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED')
                    if name==names[0] and not os.path.samestat(os.fstat(lock),st):
                        raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED')
                    files[name]=f.read()
            # A mirror alone cannot account for a 5959 writer's last acknowledged login/logout.
            try:entries=json.loads(files['session-ledger.json'])
            except (ValueError,UnicodeError,RecursionError):raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED') from None
            if not isinstance(entries,dict) or any(type(v) not in (int,float) for v in entries.values()):
                raise ValueError('AUTH_LEDGER_MIGRATION_REQUIRED')
            return files


def carry_fresh_auth(previous, prefix):
    files=previous_auth_files(previous)
    with _secure_fd(Path(prefix)/'state/auth') as (directory,owner):
        if not stat.S_ISDIR(owner.st_mode) or stat.S_IMODE(owner.st_mode)!=0o700 or os.listdir(directory):
            raise ValueError('AUTH_LEDGER_MIGRATION_DESTINATION_INVALID')
        for name,raw in files.items():
            fd=os.open(name,os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_WRONLY,0o600,dir_fd=directory)
            with os.fdopen(fd,'wb') as f:
                if os.geteuid()==0:os.fchown(fd,owner.st_uid,owner.st_gid)
                f.write(raw);f.flush();os.fsync(fd)
        os.fsync(directory)


def verify_launch_access(prefix, release, *, new_site=False):
    # Verify actual kernel permissions before fresh-install authorizes any SQL mutation.
    service_env(prefix)
    env = {'PATH':'/usr/bin:/bin','XUNJIA_BUSINESS_SERVICE':'1','PYTHONDONTWRITEBYTECODE':'1'}
    check = ("import os,runpy,sys; "
             "r=runpy.run_path(sys.argv[1]); app,_,_,env=r['prepare_launch'](); "
             "os.environ.update(env); sys.path.insert(0,str(app)); "
             "from server.auth import AuthConfig,AuthService,initialize_new_state; cfg=AuthConfig.from_env(); "
             + ("initialize_new_state(cfg.state_dir); " if new_site else "") +
             "AuthService(cfg,managed=True); "
             "import server.app")
    subprocess.run(['/usr/sbin/runuser','-u',ACCOUNT,'--',str(release/'venv/bin/python'),
                    '-I','-B','-c',check,str(release/'app/deploy/runtime.py')],
                   env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,check=True,timeout=60)


def service_env(prefix):
    """Copy the operator-owned canonical config, preserving literal parsing and file secrecy."""
    uid,gid=account()
    folder=prefix/'.business'
    original=prefix/'config/xunjia.env'
    if (folder.resolve()!=folder or folder.stat().st_uid!=0 or folder.stat().st_mode & 0o022
            or original.resolve()!=original):
        raise ValueError('BUSINESS_SERVICE_PATH_UNSAFE')
    src=os.open(original,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(src,'rb') as stream:
        info=os.fstat(stream.fileno())
        if info.st_uid!=0 or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) not in (0o400,0o600):
            raise ValueError('BUSINESS_ENV_UNSAFE')
        fd,tmp=tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd,'wb') as out:
                shutil.copyfileobj(stream,out)
                out.flush()
                os.fchown(out.fileno(),uid,gid)
                os.fchmod(out.fileno(),0o400)
                os.fsync(out.fileno())
            os.replace(tmp,folder/'xunjia.env')
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('prefix',type=Path)
    args=parser.parse_args()
    service_env(args.prefix)
