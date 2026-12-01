"""Transactional, locked, recoverable offline releases. Does not execute database DDL.
Mutable config/state are shared. A single current symlink selects app AND venv.
The only managed service is an explicitly named xunjia-agent*.service.
"""
from __future__ import annotations
import argparse
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit
sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (validate_config, DeployError, atomic_json, config_fingerprint, effective_env,
                    fsync_dir, health_url, load_json, read_env, safe_prefix,
                    safe_service, snapshot_payload,
                    verify_bundle, verify_payload)
from sysutil import DATABASE, DiskSpaceError, exclusive_lock, require_free_space, tree_bytes, verified_once
from release_signature import SignatureError, check_bundle
TERMINAL = {'COMMITTED', 'ABORTED', 'RECOVERED'}


def require_business_database(cfg):
    """Migrations, fresh DDL and QA history are bound to this one schema name."""
    try:
        path = urlsplit(cfg.get('XUNJIA_DATABASE_URL', '')).path
    except ValueError:
        raise DeployError('CONFIG_DATABASE_URL_INVALID') from None
    if path != '/' + DATABASE:
        raise DeployError('CONFIG_DATABASE_MUST_BE_XUNJIA_BUSINESS', 'XUNJIA_DATABASE_URL must select ' + DATABASE)
def run(command: list[str], *, env=None, timeout=240, pass_fds=()) -> str:
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=timeout, pass_fds=pass_fds)
    except (OSError, subprocess.TimeoutExpired):
        raise DeployError('SUBPROCESS_UNAVAILABLE', Path(command[0]).name) from None
    if result.returncode:
        # Commands may include application import failures with DSNs. Never echo stderr.
        raise DeployError('SUBPROCESS_FAILED', Path(command[0]).name + ' exit=' + str(result.returncode))
    return result.stdout.strip()
def lock_private_file(locks, path, *, unsafe_parent, unsafe_file):
    if path.parent.resolve() != path.parent:
        raise DeployError(unsafe_parent)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    def private(fd):
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise DeployError(unsafe_file)
    locks.enter_context(exclusive_lock(path, verify=private))


@contextlib.contextmanager
def deployment_lock(path, nofollow, busy_detail=''):
    with exclusive_lock(path, lambda: DeployError('DEPLOY_BUSY', busy_detail), nofollow=bool(nofollow)):
        yield


def install_offline_dependencies(bundle, python, env, runner, **install_options):
    pip = [str(python), '-m', 'pip']
    try:
        runner([*pip, '--version'], env=env)
    except DeployError:
        wheels = list((bundle / 'wheels/common').glob('pip-*.whl'))
        if len(wheels) != 1:
            raise DeployError('PIP_BOOTSTRAP_MISSING')
        env['PYTHONPATH'] = str(wheels[0])
        runner([*pip, 'install', '--no-index', '--no-deps', str(wheels[0])], env=env)
        env.pop('PYTHONPATH', None)
    runner([*pip, 'install', '--no-index', '--no-deps',
            '--find-links=' + str(bundle / 'wheels' / platform.machine()),
            '--find-links=' + str(bundle / 'wheels/common'), '-r', str(bundle / 'requirements.lock')],
           env=env, **install_options)
    runner([*pip, 'check'], env=env)


def process_owns_listener(pid, port):
    sockets = set()
    for fd in (Path('/proc') / str(pid) / 'fd').iterdir():
        try:
            link = os.readlink(fd)
        except FileNotFoundError:
            continue
        if link.startswith('socket:['):
            sockets.add(link[8:-1])
    for name in ('tcp', 'tcp6'):
        for line in (Path('/proc/net') / name).read_text().splitlines()[1:]:
            fields = line.split()
            if (len(fields) > 9 and fields[3] == '0A'
                    and int(fields[1].split(':')[-1], 16) == int(port) and fields[9] in sockets):
                return True
    return False


class SystemService:
    def __init__(self, name: str, prefix: Path):
        self.name = safe_service(name)
        self.prefix = prefix
    def prepare_business_account(self):
        from business_access import account
        account(create=True)

    def prepare_business_release(self, release, *, fresh=False):
        from business_access import prepare
        prepare(self.prefix,release,fresh=fresh)

    def exists(self):
        result = subprocess.run(['systemctl', 'show', self.name, '--property=LoadState', '--value'],
                                capture_output=True, text=True)
        return result.returncode == 0 and result.stdout.strip() == 'loaded'
    def active(self):
        # systemctl may return zero after ignoring a request inside a chroot.
        # Only an explicitly loaded unit can be considered active.
        if not shutil.which('systemctl') or not self.exists(): return False
        return subprocess.run(['systemctl','is-active','--quiet',self.name],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode == 0
    def validate(self):
        if not shutil.which('systemctl') or not self.exists(): return
        state=run(['systemctl','show',self.name,'--property=ActiveState','--value'],timeout=10)
        if state not in ('active','inactive','failed'):
            raise DeployError('SERVICE_TRANSITION_IN_PROGRESS')
        result = run(['systemctl','show',self.name,'--property=ExecStart','--value'], timeout=15)
        # The stable app path, not an obsolete release path, must own the entrypoint.
        script = str(self.prefix/'app/deploy/start.sh')
        old_entry = str(self.prefix/'venv/bin')
        if script not in result and not (old_entry in result and 'server.app:create_app' in result):
            raise DeployError('SERVICE_ENTRYPOINT_MISMATCH', 'review the dedicated xunjia unit before switching')
        if 'njcb' in result.lower() or 'nanyin' in result.lower():
            raise DeployError('OTHER_SERVICE_FORBIDDEN')
    def main_pid(self):
        text=run(['systemctl','show',self.name,'--property=MainPID','--value'],timeout=10)
        return int(text) if text.isdigit() else 0
    def owns_listener(self,port):
        pid=self.main_pid()
        if not pid:return False
        try:
            return process_owns_listener(pid, port)
        except (OSError, ValueError):
            return False
    def stop(self):
        self.validate()
        from upgrade_supervisor import unit_status, unit_quiescent, InstallerNotStopped
        try:
            before = unit_status(self.name)
            if (before.get('Id') != self.name or before.get('Names', self.name).split() != [self.name]
                    or before.get('ControlGroup', '') not in ('', '/system.slice/' + self.name)):
                raise DeployError('SERVICE_IDENTITY_UNPROVEN')
            if before.get('LoadState') != 'not-found':
                run(['systemctl','stop',self.name], timeout=120)
            after = unit_status(self.name)
            if after.get('Id') != self.name or not unit_quiescent(self.name, after):
                raise DeployError('SERVICE_STOP_NOT_CONFIRMED')
        except InstallerNotStopped:
            raise DeployError('SERVICE_STOP_NOT_CONFIRMED') from None
    def start(self): run(['systemctl','start',self.name], timeout=120)
    def assert_quiescent(self):
        from upgrade_supervisor import unit_status, unit_quiescent, InstallerNotStopped
        try:
            status = unit_status(self.name)
            if (status.get('Id') != self.name or status.get('Names', self.name).split() != [self.name]
                    or not unit_quiescent(self.name, status)):
                raise DeployError('SERVICE_STOP_NOT_CONFIRMED')
        except InstallerNotStopped:
            raise DeployError('SERVICE_STOP_NOT_CONFIRMED') from None
def read_health(url: str) -> dict:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw): return None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(url, timeout=3) as response:
            body = response.read(65537)
            if len(body)>65536: raise DeployError('HEALTH_RESPONSE_TOO_LARGE')
            parsed = json.loads(body)
            if response.status != 200: raise DeployError('HEALTH_NOT_READY')
            if not isinstance(parsed,dict) or not isinstance(parsed.get('data'),dict):
                raise DeployError('HEALTH_CONTRACT_INVALID')
            return parsed['data']
    except urllib.error.HTTPError as exc:
        exc.close()
        raise DeployError('HEALTH_NOT_READY', 'HTTP '+str(exc.code)) from None
    except (OSError, ValueError, urllib.error.URLError):
        raise DeployError('HEALTH_UNAVAILABLE') from None
class Manager:
    def __init__(self, bundle: Path, prefix: Path, service=None, *, timeout=45,
                 poll=1.0, phase_hook=None):
        self.bundle = bundle.resolve()
        self.prefix = safe_prefix(prefix)
        self.service = service or SystemService(os.getenv('XUNJIA_SERVICE','xunjia-agent.service'),self.prefix)
        self.timeout, self.poll = timeout, poll
        self.phase_hook = phase_hook  # Injection for synthetic fault tests only; never read from env/CLI.
    def phase(self, txn, value):
        txn['phase'] = value
        atomic_json(self.txn_path(txn['id']), txn)
        if self.phase_hook: self.phase_hook(value, self, txn)
    def bind_upgrade(self, txn):
        job = os.environ.get('XUNJIA_UPGRADE_JOB_ID', '')
        if job:
            if not re.fullmatch('[0-9a-f]{32}', job):raise DeployError('INVALID_UPGRADE_JOB')
            txn['upgrade_job'] = job
    def txn_path(self, rid): return self.prefix/'deployments'/(rid+'.json')
    @contextlib.contextmanager
    def lock(self):
        self.prefix.mkdir(parents=True, exist_ok=True)
        path = self.prefix/'.xunjia-deploy.lock'
        with deployment_lock(path, getattr(os, 'O_NOFOLLOW', 0), 'another install/rollback/recovery holds the lock'):
            yield
    def unfinished(self):
        records = (load_json(path) for path in (self.prefix / 'deployments').glob('*.json'))
        return [record for record in records if record.get('phase') not in TERMINAL]
    def ensure_idle(self):
        if self.unfinished(): raise DeployError('RECOVERY_REQUIRED', 'run 03-recover.sh --apply before another update')
    def link_target(self, path):
        if not path.is_symlink(): return None
        return str(path.resolve())
    def current(self):
        p = self.prefix/'current'
        if not p.is_symlink():
            if p.exists():raise DeployError('CURRENT_NOT_A_SYMLINK')
            return None
        resolved = p.resolve()
        if not resolved.is_relative_to(self.prefix) or not resolved.is_dir():
            raise DeployError('CURRENT_RELEASE_INVALID')
        for name in ('app','venv'):
            alias = self.prefix/name
            if not alias.is_symlink() or os.readlink(alias) != 'current/'+name:
                raise DeployError('LAYOUT_ALIAS_CHANGED', name)
        return resolved
    def validate_release(self, release: Path):
        if not release.resolve().is_relative_to(self.prefix) or not release.is_dir():
            raise DeployError('ROLLBACK_TARGET_INVALID')
        meta = load_json(release/'RELEASE.json')
        verify_payload(release/'app', meta['payload'])
        py = release/'venv/bin/python'
        if not py.is_file(): raise DeployError('ROLLBACK_VENV_MISSING')
        # Interpreter and import smoke, without constructing app or touching a DB.
        env = {k:v for k,v in os.environ.items() if not k.startswith(('XUNJIA_','QB_'))}
        env.update(PYTHONPATH=str(release/'app'), PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
        run([str(py),'-c','import server.app, relay.file_gateway; print("ok")'],env=env)
        run([str(py),'-m','pip','check'], env=env)
        return meta
    def config_sources(self):
        candidates = [self.prefix/'config']
        old = self.prefix/'app/config'
        if old.is_dir() and old.resolve() != candidates[0].resolve(): candidates.append(old)
        return [p for p in candidates if p.is_dir()]
    def candidate_config(self):
        paths = self.config_sources()
        values = {}
        for folder in paths:
            for name, content in config_fingerprint(folder).items():
                if name in values and values[name] != content:
                    raise DeployError('CONFIG_CONFLICT', name)
                values[name] = content
        envfile = next((p/'xunjia.env' for p in paths if (p/'xunjia.env').is_file()), self.bundle/'config/xunjia.env')
        cfg = read_env(envfile)
        validate_config(cfg,config_dir=envfile.parent)
        return envfile, cfg
    def platform_check(self):
        arch = platform.machine()
        if arch not in ('x86_64','aarch64'): raise DeployError('CPU_UNSUPPORTED', arch)
        try: libc = tuple(map(int, os.confstr('CS_GNU_LIBC_VERSION').split()[-1].split('.')[:2]))
        except (ValueError, OSError, AttributeError): raise DeployError('GLIBC_UNVERIFIED') from None
        if libc < (2,28): raise DeployError('GLIBC_TOO_OLD', 'requires glibc 2.28 or newer')
        if not (self.bundle/'wheels'/arch).is_dir(): raise DeployError('WHEELHOUSE_MISSING', arch)
        return arch
    def preflight(self, *, check_business=True):
        version = verified_once(self.bundle, verify_bundle)
        try:signature = check_bundle(self.bundle, self.prefix)
        except SignatureError as exc:raise DeployError(str(exc)) from None
        arch = self.platform_check()
        self.service.validate()
        self.ensure_idle()
        envfile, cfg = self.candidate_config()
        require_business_database(cfg)
        existing = self.current()
        if existing:
            self.validate_release(existing)
            if check_business and isinstance(self.service,SystemService):
                from business_access import transition_required
                transition_required(self,version)
        elif (self.prefix/'app').exists():
            self.validate_legacy()
        return {'integrity':'verified','signature':signature['signature'],'build_id':version['build_id'],'architecture':arch,
                'config_source':str(envfile),'configuration_missing':validate_config(cfg,config_dir=envfile.parent),
                'service_active':self.service.active(),'database_changes':False}
    def validate_legacy(self):
        app, venv = self.prefix/'app', self.prefix/'venv'
        if not app.is_dir() or not (app/'server/app.py').is_file() or not (venv/'bin/python').is_file():
            raise DeployError('LEGACY_LAYOUT_INCOMPLETE', 'both previous app and venv are required')
        if not app.resolve().is_relative_to(self.prefix) or not venv.resolve().is_relative_to(self.prefix):
            raise DeployError('LEGACY_LAYOUT_OUTSIDE_PREFIX')
        text = (app/'server/app.py').read_text(encoding='utf8')
        if 'XUNJIA_DATABASE_URL' not in text: raise DeployError('NOT_XUNJIA_APPLICATION')
        snapshot_payload(app)
    def commit_config(self, txn):
        """Migrate the WHOLE config directory once; never overwrite a real file."""
        sources = self.config_sources()
        fingerprints = {str(p):config_fingerprint(p) for p in sources}
        dest = self.prefix/'config'
        dest.mkdir(mode=0o700, exist_ok=True)
        if dest.is_symlink(): raise DeployError('SHARED_CONFIG_SYMLINK_FORBIDDEN')
        for folder in sources:
            if folder.resolve() == dest.resolve(): continue
            if config_fingerprint(folder) != fingerprints[str(folder)]: raise DeployError('CONFIG_CHANGED_DURING_PREPARATION')
            for p in sorted(folder.rglob('*')):
                rel = p.relative_to(folder); q = dest/rel
                if q.exists() or q.is_symlink():
                    if p.is_dir() and not p.is_symlink() and q.is_dir(): continue
                    a = config_fingerprint(folder).get(str(rel))
                    b = config_fingerprint(dest).get(str(rel))
                    if a != b: raise DeployError('CONFIG_CONFLICT', str(rel))
                    continue
                q.parent.mkdir(parents=True, exist_ok=True)
                if p.is_symlink(): q.symlink_to(os.readlink(p))
                elif p.is_dir(): q.mkdir(exist_ok=True)
                elif p.is_file(): shutil.copy2(p,q)
                else: raise DeployError('CONFIG_SPECIAL_FILE', str(rel))
        if not (dest/'xunjia.env').exists():
            # On first installation, only this editable operator config is imported.
            shutil.copy2(self.bundle/'config/xunjia.env', dest/'xunjia.env')
            for p in sorted((self.bundle/'config').rglob('*')):
                rel = p.relative_to(self.bundle/'config'); q = dest/rel
                if rel.as_posix() == 'release-signing.pub':
                    continue  # The install media cannot supply its own independent site trust anchor.
                if p.is_file() and not q.exists() and not p.is_symlink():
                    q.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(p,q)
        os.chmod(dest,0o700)
        read_env(dest/'xunjia.env')
        txn['config_path']=str(dest/'xunjia.env')
    def python_base(self):
        for candidate in (self.prefix/'python/bin/python3.12', Path(shutil.which('python3.12') or '/nonexistent')):
            if candidate.is_file():
                run([str(candidate),'-c','import sys; assert sys.version_info[:2]==(3,12)'])
                return candidate
        # Runtime extraction is explicit, confined, and never overlays a system Python.
        if platform.machine()!='aarch64': raise DeployError('PYTHON312_MISSING')
        archive=self.bundle/'runtime/python-runtime-aarch64.tar.gz'
        if not archive.is_file() or (self.prefix/'python').exists(): raise DeployError('PYTHON312_MISSING')
        import tarfile
        temporary=self.prefix/('.python-'+uuid.uuid4().hex)
        temporary.mkdir(mode=0o700)
        try:
            import posixpath
            with tarfile.open(archive) as tar:
                members=tar.getmembers();links=[]
                for item in members:
                    rel=Path(item.name)
                    if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel.parts[0]!='python':
                        raise DeployError('RUNTIME_ARCHIVE_UNSAFE')
                    dest=temporary/rel
                    if item.isdir():dest.mkdir(parents=True,exist_ok=True)
                    elif item.isfile():
                        dest.parent.mkdir(parents=True,exist_ok=True)
                        with tar.extractfile(item) as source, dest.open('xb') as target:shutil.copyfileobj(source,target)
                        dest.chmod(item.mode & 0o777)
                    elif item.issym() or item.islnk():links.append(item)
                    else:raise DeployError('RUNTIME_ARCHIVE_SPECIAL_FILE')
                # Materialize confined links only after regular files are extracted.
                for item in links:
                    dest=temporary/item.name
                    base=posixpath.dirname(item.name) if item.issym() else ''
                    link=Path(posixpath.normpath(posixpath.join(base,item.linkname)))
                    if link.is_absolute() or '..' in link.parts or not link.parts or link.parts[0]!='python':
                        raise DeployError('RUNTIME_LINK_OUTSIDE_PREFIX')
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    if item.issym():dest.symlink_to(item.linkname)
                    else:os.link(temporary/link,dest)
            py=temporary/'python/bin/python3.12'
            run([str(py),'-c','import sys; assert sys.version_info[:2]==(3,12)'])
            os.replace(temporary/'python',self.prefix/'python')
            return self.prefix/'python/bin/python3.12'
        finally: shutil.rmtree(temporary,ignore_errors=True)
    def release_bytes(self):
        """Upper estimate of one release: copied payload plus unpacked wheels of this platform."""
        import zipfile
        total=sum(tree_bytes(self.bundle/name) for name in ('app','deploy','scripts','sql','dify','frontend')
                  if (self.bundle/name).is_dir())
        for folder in (self.bundle/'wheels/common', self.bundle/'wheels'/platform.machine()):
            for wheel in folder.glob('*.whl'):
                with zipfile.ZipFile(wheel) as archive:
                    total+=sum(item.file_size for item in archive.infolist())
        return total
    def prepare_release(self, txn, version):
        try:require_free_space(self.prefix, self.release_bytes())
        except DiskSpaceError as exc:raise DeployError(str(exc), 'release staging') from None
        release=Path(txn['target']); release.mkdir(parents=True, mode=0o700)
        app=release/'app'
        shutil.copytree(self.bundle/'app',app)
        for name in ('deploy','scripts','sql'):
            shutil.copytree(self.bundle/name,app/name)
        if (self.bundle/'dify').is_dir():
            shutil.copytree(self.bundle/'dify',app/'dify')
        shutil.copytree(self.bundle/'frontend',app/'frontend')
        (app/'config').symlink_to(self.prefix/'config',target_is_directory=True)
        shutil.copy2(self.bundle/'VERSION.json',app/'VERSION.json')
        atomic_json(app/'.deployment.json',{'prefix':str(self.prefix),'release_id':txn['id'],'build_id':version['build_id']})
        base=self.python_base()
        venv=release/'venv'
        run([str(base),'-m','venv',str(venv)])
        env={k:v for k,v in os.environ.items() if not k.startswith(('XUNJIA_','QB_','PIP_'))}
        env.update(PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1')
        py=venv/'bin/python'
        install_offline_dependencies(self.bundle, py, env, run)
        env['PYTHONPATH']=str(app)
        run([str(py),'-c','import server.app, relay.file_gateway, relay.protocol; print("ok")'],env=env)
        self.phase(txn,'STAGED')
        return release
    def set_current(self, target: Path | None):
        p=self.prefix/'current'
        if target is None:
            if p.is_symlink(): p.unlink()
            fsync_dir(self.prefix); return
        temporary=self.prefix/('.current-'+uuid.uuid4().hex)
        temporary.symlink_to(target,target_is_directory=True)
        os.replace(temporary,p); fsync_dir(self.prefix)
    def migrate_layout(self, txn):
        """One-time old-layout migration, with a durable record for each move."""
        if self.current():
            self.phase(txn,'LAYOUT_READY');return
        legacy_app=self.prefix/'app'
        if legacy_app.exists():
            self.validate_legacy()
            holder=self.prefix/'backups'/txn['id']
            holder.mkdir(parents=True,mode=0o700)
            # Record destinations before moves so interrupted migration can be recovered.
            txn['legacy_backup']=str(holder)
            txn['previous']=str(holder/'legacy-release')
            self.phase(txn,'MIGRATING')
            old_fingerprint=snapshot_payload(legacy_app)
            for name in ('app','venv'):
                os.replace(self.prefix/name,holder/('previous-'+name))
            previous_app=holder/'previous-app'
            cfg=previous_app/'config'
            if cfg.exists() or cfg.is_symlink():
                os.replace(cfg,holder/'original-config')
            cfg.symlink_to(self.prefix/'config',target_is_directory=True)
            legacy=holder/'legacy-release';legacy.mkdir()
            (legacy/'app').symlink_to(previous_app,target_is_directory=True)
            (legacy/'venv').symlink_to(holder/'previous-venv',target_is_directory=True)
            atomic_json(legacy/'RELEASE.json',{'legacy':True,'build_id':None,'release_id':None,
                        'previous':None,'payload':old_fingerprint})
            self.set_current(legacy)
        for name in ('app','venv'):
            p=self.prefix/name
            if p.exists() or p.is_symlink(): raise DeployError('LAYOUT_ALIAS_OCCUPIED',name)
            p.symlink_to('current/'+name,target_is_directory=True)
        self.phase(txn,'LAYOUT_READY')
    def check_health(self, release: Path, cfg: dict, *, old_boot=None):
        meta=load_json(release/'RELEASE.json')
        legacy=meta.get('legacy',False)
        url=health_url(cfg,'/api/health' if legacy else '/api/health/ready')
        end=time.monotonic()+self.timeout
        last='HEALTH_UNAVAILABLE'
        while True:
            try:
                data=read_health(url)
                if data.get('service')!='xunjia' or data.get('ready') is not True:
                    raise DeployError('HEALTH_NOT_READY')
                if isinstance(self.service,SystemService):
                    if legacy:
                        if not self.service.owns_listener(cfg.get('XUNJIA_PORT','18770')):
                            raise DeployError('HEALTH_WRONG_PROCESS')
                    elif data.get('pid')!=self.service.main_pid():raise DeployError('HEALTH_WRONG_PROCESS')
                if not legacy:
                    if data.get('build_id')!=meta['build_id'] or data.get('release_id')!=meta['release_id']:
                        raise DeployError('HEALTH_WRONG_RELEASE')
                    if not data.get('boot_id') or old_boot and data['boot_id']==old_boot:
                        raise DeployError('HEALTH_OLD_PROCESS')
                return data
            except DeployError as exc: last=exc.code
            if time.monotonic()>=end: raise DeployError(last)
            time.sleep(self.poll)
    def old_boot(self,cfg):
        try: return read_health(health_url(cfg,'/api/health')).get('boot_id')
        except DeployError: return None
    def stop_for_switch(self, txn, active, *, pristine_without_systemd=False):
        if active:
            txn['service_touched'] = True
            self.phase(txn, 'STOPPING')
            self.service.stop()
        elif hasattr(self.service, 'assert_quiescent') and not pristine_without_systemd:
            txn['quiescence_required'] = True
            self.phase(txn, 'STOPPING')
            self.service.assert_quiescent()
        self.recover_quote_credentials()

    def recover_quote_credentials(self):
        """Deployment EX is held; repair credentials before any old-code start."""
        if self.service.active():raise DeployError('SERVICE_STOP_NOT_CONFIRMED')
        root=Path(__file__).resolve().parents[1]
        code=root/'app' if (root/'app/server/quote_credentials.py').is_file() else root
        if str(code) not in sys.path:sys.path.insert(0,str(code))
        try:
            from server import quote_credentials, quote_deployment
            for module in (quote_credentials,quote_deployment):
                if Path(module.__file__).resolve()!=code/'server'/Path(module.__file__).name:
                    raise ValueError('QUOTE_RECOVERY_CODE_IDENTITY_MISMATCH')
            cfg=effective_env(read_env(self.prefix/'config/xunjia.env'),self.prefix,self.prefix/'app')
            return quote_credentials.recover_for_deployment(
                Path(cfg.get('QB_CONFIG_DIR') or self.prefix/'config/innodealing'),
                state_directory=Path(cfg.get('XUNJIA_STATE_DIR') or self.prefix/'state'))
        except Exception as exc:
            raise DeployError('QUOTE_CREDENTIAL_RECOVERY_REQUIRED', type(exc).__name__) from exc
    def restoration_receipt(self,txn,release,before,health):
        """Bind completed restoration to this job and this verified process boot."""
        if not txn.get('upgrade_job') or not release:return
        meta=load_json(release/'RELEASE.json')
        if (not health.get('boot_id') or health.get('build_id')!=meta['build_id']
                or health.get('release_id')!=meta.get('release_id')):return
        txn['restoration']={'job_id':txn['upgrade_job'],'transaction':txn['id'],
            'release':str(release),'config_before_start':before,
            'health':{key:health.get(key) for key in ('build_id','release_id','boot_id','pid')}}
    def pristine_without_systemd(self):
        """Without a service manager, only a prefix holding just this lock is a first, stopped installation.

        Established before creating any release or journal; never inferred from a
        partially prepared tree or reused for recovery/rollback.
        """
        if not isinstance(self.service, SystemService) or shutil.which('systemctl'):
            return False
        unit_roots = ('/etc/systemd/system', '/run/systemd/system', '/run/systemd/transient',
                      '/usr/lib/systemd/system', '/lib/systemd/system')
        if (not all(path.name == '.xunjia-deploy.lock' for path in self.prefix.iterdir())
                or any(os.path.lexists(Path(root) / (self.service.name + suffix))
                       for root in unit_roots for suffix in ('', '.d'))):
            raise DeployError('SERVICE_STOP_NOT_CONFIRMED')
        return True
    def prepare_candidate(self, txn, version, previous):
        """Stage the release and commit configuration while the old service still runs unchanged."""
        sources={str(p):config_fingerprint(p) for p in self.config_sources()}
        envfile,cfg=self.candidate_config()
        if txn['active_before']: validate_config(cfg,ready=True,config_dir=envfile.parent)
        release=self.prepare_release(txn,version)
        if sources!={str(p):config_fingerprint(p) for p in self.config_sources()}:
            raise DeployError('CONFIG_CHANGED_DURING_PREPARATION')
        if self.current()!=previous:raise DeployError('CURRENT_CHANGED_DURING_PREPARATION')
        self.service.validate()
        if self.service.active()!=txn['active_before']:raise DeployError('SERVICE_STATE_CHANGED_DURING_PREPARATION')
        self.commit_config(txn)
        return release
    def install(self, *, on_stopped=None):
        """`on_stopped` runs once after the old service is proven stopped and before the switch."""
        with self.lock():
            pristine_without_systemd = self.pristine_without_systemd()
            self.preflight()
            version=load_json(self.bundle/'VERSION.json')
            from business_access import transition_required
            transition = isinstance(self.service, SystemService) and transition_required(self,version)
            previous=self.current()
            rid=time.strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:10]
            txn={'id':rid,'operation':'install','previous':str(previous) if previous else None,
                 'target':str(self.prefix/'releases'/rid),'active_before':self.service.active(),
                 'service_touched':False,'switched':False,'phase':'PREPARING'}
            self.bind_upgrade(txn)
            self.phase(txn,'PREPARING')
            try:
                release=self.prepare_candidate(txn,version,previous)
                if not transition and (self.prefix/'.business').is_dir() and isinstance(self.service, SystemService):
                    self.service.prepare_business_release(release)
                (self.prefix/'state').mkdir(mode=0o700,exist_ok=True)
                cfg=effective_env(read_env(self.prefix/'config/xunjia.env'),self.prefix,release/'app')
                oldboot=self.old_boot(cfg) if txn['active_before'] else None
                self.stop_for_switch(txn, txn['active_before'], pristine_without_systemd=pristine_without_systemd)
                if transition:
                    from fresh_install import install_unit, verify_service
                    from business_access import verify_launch_access
                    verify_service(self)
                    if self.service.active() or not transition_required(self,version):
                        raise DeployError('BUSINESS_MIGRATION_SOURCE_CHANGED')
                    txn['business_user_transition']=True
                    self.phase(txn,'SERVICE_PRIVILEGE_MIGRATING')
                    # Disable the old root launch path before transferring any state ownership.
                    install_unit(self)
                    self.service.prepare_business_release(release,fresh=True)
                    verify_launch_access(self.prefix,release)
                if on_stopped is not None:
                    # A schema change outlives the process. Record rollback authority
                    # before entering any migration, including a callback interrupted by power loss.
                    base = load_json(previous/'RELEASE.json')['build_id'] if previous else None
                    allowed = version.get('rollback_compatible_builds')
                    txn['schema_migration'] = {'target_build': version['build_id'], 'previous_build': base,
                                               'rollback_verified': bool(base and isinstance(allowed, list) and base in allowed)}
                    self.phase(txn, 'DATABASE_MIGRATING')
                    on_stopped()
                self.migrate_layout(txn)
                atomic_json(release/'RELEASE.json',{'legacy':False,'build_id':version['build_id'],
                    'release_id':rid,'previous':txn['previous'],'schema_migration':txn.get('schema_migration'),'business_user_transition':txn.get('business_user_transition',False),'payload':snapshot_payload(release/'app')})
                # Journal is durable BEFORE the single atomic current-pointer operation.
                txn['switched']=True; self.phase(txn,'SWITCHING')
                self.set_current(release)
                self.phase(txn,'STARTING')
                if txn['active_before']:
                    self.service.start(); self.check_health(release,cfg,old_boot=oldboot)
                self.phase(txn,'COMMITTED')
                return {'status':'running_verified' if txn['active_before'] else 'installed_stopped',
                        'release_id':rid,'build_id':version['build_id'],'config':str(self.prefix/'config/xunjia.env')}
            except BaseException as exc:
                self.restore(txn)
                raise exc
    def discard_failed_target(self, txn):
        if txn['operation']!='install':return
        candidate=Path(txn['target'])
        current=self.prefix/'current'
        if candidate.parent!=self.prefix/'releases' or candidate.name!=txn['id']:
            raise DeployError('INVALID_FAILED_RELEASE_PATH')
        if current.is_symlink() and current.resolve()==candidate.resolve():return
        if candidate.is_dir() and not candidate.is_symlink():shutil.rmtree(candidate)
    def restore(self, txn):
        """Used by failed install, failed rollback, and explicit crash recovery."""
        try:
            # Preparation failure has not touched the running service/current pointer.
            # Do not silently overwrite an externally changed pointer during abort.
            if (not txn.get('service_touched') and not txn.get('quiescence_required')
                    and not txn.get('switched') and txn['phase'] not in ('MIGRATING','LAYOUT_READY')):
                self.phase(txn,'ABORTED');self.discard_failed_target(txn);return
            # Inactive MainPID does not prove the unit's descendants stopped.
            # Recovery must pass the same unit/cgroup gate as forward cutover.
            self.service.stop()
            if txn.get('business_user_transition'):
                raise DeployError('LEGACY_ROOT_RESTART_FORBIDDEN')
            proof = txn.get('schema_migration')
            if proof is not None:
                previous_version = Path(txn['previous'])/'RELEASE.json' if txn.get('previous') else None
                if (not proof['rollback_verified'] or previous_version is None
                        or load_json(previous_version)['build_id'] != proof['previous_build']):
                    raise DeployError('MIGRATED_DATABASE_ROLLBACK_UNPROVEN')
            self.recover_quote_credentials()
            txn.pop('restoration',None)
            previous=Path(txn['previous']) if txn.get('previous') else None
            holder=Path(txn['legacy_backup']) if txn.get('legacy_backup') else None
            if holder and not (holder/'legacy-release/RELEASE.json').is_file():
                # Migration interrupted before both prior artifacts became a managed release.
                for name in ('app','venv'):
                    saved=holder/('previous-'+name); live=self.prefix/name
                    if saved.exists() or saved.is_symlink():
                        if live.is_symlink() and os.readlink(live)=='current/'+name: live.unlink()
                        if live.exists() or live.is_symlink(): raise DeployError('RECOVERY_PATH_CONFLICT',name)
                        os.replace(saved,live)
                cfg=self.prefix/'app/config'
                original=holder/'original-config'
                if original.exists() and not cfg.exists() and not cfg.is_symlink():
                    os.replace(original,cfg)
                previous=None
                self.set_current(None)
            elif previous:
                self.validate_release(previous)
                for name in ('app','venv'):
                    p=self.prefix/name
                    if not p.exists() and not p.is_symlink():p.symlink_to('current/'+name,target_is_directory=True)
                self.set_current(previous)
            elif txn.get('switched') or txn['phase'] in ('LAYOUT_READY','SWITCHING','STARTING'):
                self.set_current(None)
                for name in ('app','venv'):
                    p=self.prefix/name
                    if p.is_symlink() and os.readlink(p)=='current/'+name:p.unlink()
            self.discard_failed_target(txn)
            if txn.get('service_touched') and txn.get('active_before'):
                before=config_fingerprint(self.prefix/'config')
                self.service.start()
                if previous:
                    cfg=effective_env(read_env(self.prefix/'config/xunjia.env'),self.prefix,previous/'app')
                    health=self.check_health(previous,cfg)
                    self.restoration_receipt(txn,previous,before,health)
                elif not self.service.active(): raise DeployError('OLD_SERVICE_RESTORE_FAILED')
            self.phase(txn,'ABORTED')
        except BaseException as error:
            if isinstance(error,DeployError):txn['recovery_code']=error.code
            txn['phase']='RECOVERY_REQUIRED';atomic_json(self.txn_path(txn['id']),txn)
            raise DeployError('RECOVERY_REQUIRED','automatic restoration did not complete; keep the journal') from None
    def require_rollback_compatible(self, current, previous_meta):
        """Rollback switches code only; schema and QA data stay at the current release."""
        released=current/'RELEASE.json'
        if released.is_file() and load_json(released).get('business_user_transition'):
            raise DeployError('LEGACY_ROOT_RESTART_FORBIDDEN')
        version=current/'app/VERSION.json'
        declared=load_json(version).get('rollback_compatible_builds') if version.is_file() else None
        if declared is None:
            metadata=current/'RELEASE.json'
            if metadata.is_file() and load_json(metadata).get('schema_migration'):
                raise DeployError('MIGRATED_DATABASE_ROLLBACK_UNPROVEN')
            return
        if not isinstance(declared,list) or previous_meta.get('build_id') not in declared:
            raise DeployError('ROLLBACK_BELOW_MINIMUM_VERSION','previous build is not declared compatible with migrated data')
    def precheck_rollback_runtime(self, previous, active):
        launcher=previous/'app/deploy/runtime.py'
        if not launcher.is_file(): raise DeployError('ROLLBACK_RUNTIME_MISSING')
        env={k:v for k,v in os.environ.items() if not k.startswith(('XUNJIA_','QB_'))}
        env.update(XUNJIA_PREFIX=str(self.prefix),XUNJIA_CONFIG_FILE=str(self.prefix/'config/xunjia.env'))
        # Verify the target's actual configuration loader without entering its executable entrypoint.
        probe=("import runpy,sys; prepare=runpy.run_path(sys.argv[1])['prepare_launch']; "
               "prepare() if sys.argv[2]=='active' else None")
        run([str(previous/'venv/bin/python'),'-I','-B','-c',probe,str(launcher),'active' if active else 'stopped'],env=env)
    def rollback(self):
        with self.lock():
            self.ensure_idle(); self.service.validate()
            current=self.current()
            if not current: raise DeployError('NO_MANAGED_RELEASE')
            current_meta=self.validate_release(current)
            if not current_meta.get('previous'): raise DeployError('NO_PREVIOUS_RELEASE')
            previous=Path(current_meta['previous'])
            previous_meta=self.validate_release(previous)  # Must pass BEFORE stopping anything.
            self.require_rollback_compatible(current, previous_meta)
            cfg=read_env(self.prefix/'config/xunjia.env')
            active=self.service.active()
            if active:
                validate_config(cfg,ready=True,config_dir=self.prefix/'config')
            self.precheck_rollback_runtime(previous,active)
            rid=time.strftime('%Y%m%d-%H%M%S')+'-rollback-'+uuid.uuid4().hex[:8]
            txn={'id':rid,'operation':'rollback','previous':str(current),'target':str(previous),
                 'active_before':active,'service_touched':False,'switched':False,'phase':'PREPARING'}
            self.bind_upgrade(txn)
            self.phase(txn,'PREPARING')
            try:
                oldboot=self.old_boot(cfg) if active else None
                self.stop_for_switch(txn, active)
                txn['switched']=True;self.phase(txn,'SWITCHING');self.set_current(previous)
                self.phase(txn,'STARTING')
                if active:
                    before=config_fingerprint(self.prefix/'config')
                    self.service.start();health=self.check_health(previous,cfg,old_boot=oldboot)
                    self.restoration_receipt(txn,previous,before,health)
                self.phase(txn,'COMMITTED')
                return {'status':'rollback_verified' if active else 'rollback_stopped',
                        'release_id':load_json(previous/'RELEASE.json').get('release_id'),
                        'config_preserved':True}
            except BaseException as exc:
                self.restore(txn);raise exc
    def recover(self):
        with self.lock():
            records=self.unfinished()
            if not records: return {'status':'no_recovery_needed'}
            if len(records)!=1: raise DeployError('MULTIPLE_INCOMPLETE_DEPLOYMENTS')
            self.service.validate()
            txn=records[0];self.restore(txn);self.phase(txn,'RECOVERED')
            return {'status':'recovered','transaction':txn['id']}
    def verify_installed(self, *, liveness=False):
        self.ensure_idle()
        current=self.current()
        if not current: raise DeployError('NO_MANAGED_RELEASE')
        meta=self.validate_release(current)
        cfg=effective_env(read_env(self.prefix/'config/xunjia.env'),self.prefix,current/'app')
        if liveness:
            value=read_health(health_url(cfg,'/api/health/live'))
            if value.get('service')!='xunjia' or value.get('build_id')!=meta['build_id'] or value.get('release_id')!=meta['release_id']:
                raise DeployError('HEALTH_WRONG_RELEASE')
        else:
            validate_config(cfg,ready=True,config_dir=self.prefix/"config");value=self.check_health(current,cfg)
        return {'status':'liveness_only' if liveness else 'business_ready',
                'build_id':meta['build_id'],'release_id':meta['release_id'],
                'automation_ready':value.get('automation_ready',False)}
def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('preflight','install','rollback','recover','verify','fresh-install'))
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--check',action='store_true')
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--package-only',action='store_true')
    parser.add_argument('--liveness',action='store_true')
    parser.add_argument('--bundle',type=Path,default=Path(__file__).resolve().parents[1])
    local_meta=Path(__file__).resolve().parents[1]/'.deployment.json'
    default_prefix=load_json(local_meta).get('prefix','/home/xunjia') if local_meta.is_file() else '/home/xunjia'
    parser.add_argument('--prefix',type=Path,default=Path(os.getenv('XUNJIA_PREFIX',default_prefix)))
    parser.add_argument('--service',default=os.getenv('XUNJIA_SERVICE','xunjia-agent.service'))
    parser.add_argument('--confirm-drop',help='fresh-install only: xunjia_business@<database host>')
    parser.add_argument('--backup-proof',type=Path,help='fresh-install only: verified backup file bound by SHA-256')
    args=parser.parse_args()
    manager=Manager(args.bundle,args.prefix,SystemService(args.service,args.prefix))
    def interrupted(signum, _frame): raise DeployError('DEPLOY_INTERRUPTED',str(signum))
    signal.signal(signal.SIGTERM,interrupted)
    try:
        if args.operation=='fresh-install':
            if args.apply and (args.check or args.dry_run):raise DeployError('CONFLICTING_FRESH_MODES')
            from fresh_install import run_fresh_install
            value=run_fresh_install(manager,apply=args.apply,confirm_drop=args.confirm_drop,
                                    backup_proof=args.backup_proof)
        elif args.operation=='verify':
            value=({'status':'package_integrity_only',**verify_bundle(args.bundle)}
                   if args.package_only else manager.verify_installed(liveness=args.liveness))
        elif args.operation=='preflight' or args.operation=='install' and not args.apply:
            value=manager.preflight();value['mode']='plan_only'
        elif args.operation=='install':
            from full_install import install_full
            value=install_full(manager)
        elif args.operation=='rollback':
            if not args.apply: raise DeployError('EXPLICIT_APPLY_REQUIRED')
            value=manager.rollback()
        else:
            if not args.apply: raise DeployError('EXPLICIT_APPLY_REQUIRED')
            value=manager.recover()
        print(json.dumps(value,ensure_ascii=False,sort_keys=True))
    except DeployError as exc:
        print(str(exc),file=sys.stderr);raise SystemExit(75 if exc.code=='DEPLOY_BUSY' else 2)
    except Exception as exc:
        print('DEPLOY_UNEXPECTED_FAILURE: '+type(exc).__name__,file=sys.stderr);raise SystemExit(3)
if __name__=='__main__': main()
