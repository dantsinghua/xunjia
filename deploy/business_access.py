"""Provision the dedicated, unprivileged business service on managed Linux installations."""
import argparse
import grp
import json
import os
from pathlib import Path
from contextlib import contextmanager
import pwd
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


def protected_dir(path, gid, mode):
    path.mkdir(mode=0o700, exist_ok=True)
    with _secure_fd(path) as (fd,info):
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0:
            raise ValueError('BUSINESS_SERVICE_PATH_UNSAFE')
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


def authorize_existing(prefix, bundle, service_name):
    from common import atomic_json, load_json, safe_prefix, safe_service, sha256
    from fresh_install import verify_service
    from manager import Manager, SystemService, run
    prefix=safe_prefix(prefix)
    if os.geteuid()!=0:
        raise ValueError('BUSINESS_MIGRATION_ROOT_REQUIRED')
    manager=Manager(bundle,prefix,SystemService(safe_service(service_name),prefix))
    manager.preflight(check_business=False)
    with manager.lock():
        manager.ensure_idle()
        verify_service(manager)
        unit=Path('/etc/systemd/system')/manager.service.name
        fragment=run(['systemctl','show',manager.service.name,'--property=FragmentPath','--value'],timeout=10)
        if (fragment!=str(unit) or unit.resolve()!=unit or unit.stat().st_uid!=0 or unit.stat().st_mode & 0o022
                or run(['systemctl','show',manager.service.name,'--property=User','--value'],timeout=10) not in ('','root')):
            raise ValueError('BUSINESS_SOURCE_UNIT_UNPROVEN')
        current=manager.current()
        if current is None:raise ValueError('BUSINESS_MANAGED_RELEASE_REQUIRED')
        old=manager.validate_release(current)
        uid,gid=account(create=True)
        from common import effective_env,read_env
        paths=effective_env(read_env(prefix/'config/xunjia.env'),prefix,current/'app')
        list(institution_files(prefix,paths))
        protected_dir(prefix/'.business',gid,0o710)
        proof={'base':old['build_id'],'target':load_json(manager.bundle/'VERSION.json')['build_id'],
               'service':manager.service.name,'unit_sha256':sha256(unit)}
        atomic_json(prefix/'.business/migrate-service.json',proof)
        return proof


def transition_required(manager, version):
    from common import DeployError, load_json, sha256
    from manager import run
    if not shutil.which('systemctl') or not manager.service.exists() or not manager.current():
        return False
    user=run(['systemctl','show',manager.service.name,'--property=User','--value'],timeout=10)
    if user==ACCOUNT:
        return False
    root=manager.prefix/'.business'
    path=root/'migrate-service.json'
    if (user not in ('','root') or not path.is_file() or path.resolve()!=path or path.stat().st_uid!=0
            or path.stat().st_mode & 0o077 or root.stat().st_uid!=0 or root.stat().st_mode & 0o022):
        raise DeployError('BUSINESS_SERVICE_PRIVILEGE_MIGRATION_REQUIRED')
    unit=Path('/etc/systemd/system')/manager.service.name
    expected={'base':load_json(manager.current()/'RELEASE.json')['build_id'],'target':version['build_id'],
              'service':manager.service.name,'unit_sha256':sha256(unit)}
    if load_json(path)!=expected:
        raise DeployError('BUSINESS_MIGRATION_AUTHORIZATION_CHANGED')
    from fresh_install import verify_service
    from common import effective_env,read_env
    verify_service(manager)
    values=effective_env(read_env(manager.prefix/'config/xunjia.env'),manager.prefix,manager.prefix/'app')
    list(institution_files(manager.prefix,values))
    return True


def prepare(prefix, release, *, fresh):
    uid, gid = account()
    protected_dir(prefix, gid, 0o710)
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


def verify_launch_access(prefix, release):
    # Verify actual kernel permissions before fresh-install authorizes any SQL mutation.
    service_env(prefix)
    env = {'PATH':'/usr/bin:/bin','XUNJIA_BUSINESS_SERVICE':'1','PYTHONDONTWRITEBYTECODE':'1'}
    check = ("import runpy,sys; from pathlib import Path; "
             "r=runpy.run_path(sys.argv[1]); app,_,_,_=r['prepare_launch'](); "
             "sys.path.insert(0,str(app)); import server.app")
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
    parser.add_argument('--authorize-existing',type=Path,metavar='VERIFIED_NEW_BUNDLE')
    parser.add_argument('--service',default='xunjia-agent.service')
    args=parser.parse_args()
    if args.authorize_existing:
        import sys
        sys.path.insert(0,str(Path(__file__).resolve().parent))
        print(json.dumps(authorize_existing(args.prefix,args.authorize_existing,args.service)))
    else:
        service_env(args.prefix)
