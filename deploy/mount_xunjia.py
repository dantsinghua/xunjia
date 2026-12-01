"""Install just the inquiry routes while keeping the shared portal available."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from html.parser import HTMLParser
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import NamedTuple
import urllib.error
import urllib.request
from urllib.parse import urlsplit

if __package__:
    from . import common, mount_bootstrap as frozen
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mount_bootstrap as frozen
    import common

MountError = frozen.MountError
atomic_write = frozen.atomic_write
digest = frozen.digest
http_read = frozen.http_read
restore_transaction = frozen.restore_transaction

DEFAULT_BACKEND = 'http://127.0.0.1:18770'
LOCATIONS = 'nginx-xunjia-locations.conf'
LEGACY_LOCATIONS = 'nginx-xunjia-locations.legacy.conf'
MAP = 'nginx-xunjia-map.conf'


def running_nginx(config):
    binary=Path(shutil.which('nginx')or'/usr/sbin/nginx').resolve()
    pid=int(Path('/run/nginx.pid').read_text().strip())
    proc=Path('/proc')/str(pid)
    if Path(os.readlink(proc/'exe')).resolve()!=binary:raise MountError('RUNNING_NGINX_BINARY_MISMATCH')
    command=(proc/'cmdline').read_bytes().decode(errors='replace').replace('\0',' ')
    if re.search(r'nginx:\s*(?:worker|cache|helper)',command):raise MountError('NGINX_MASTER_REQUIRED')
    words=shlex.split(command)
    configs=[]
    for i,word in enumerate(words):
        if word=='-p' or word.startswith('-p') and len(word)>2:raise MountError('RUNNING_NGINX_PREFIX_UNREVIEWED')
        if word=='-c':
            if i+1>=len(words):raise MountError('RUNNING_NGINX_CONFIG_MISMATCH')
            configs.append(words[i+1])
        elif word.startswith('-c') and len(word)>2:configs.append(word[2:])
    if not configs:
        info=subprocess.run([str(binary),'-V'],capture_output=True,text=True,timeout=15)
        match=re.search(r'--conf-path=([^\s]+)',info.stdout+' '+info.stderr)
        if info.returncode or not match:raise MountError('RUNNING_NGINX_CONFIG_UNVERIFIED')
        configs=[match[1].strip('\'"')]
    if len(configs)!=1 or Path(configs[0])!=config/'nginx.conf':raise MountError('RUNNING_NGINX_CONFIG_MISMATCH')
    return binary

def nginx_run(binary, main, operation):
    args = [str(binary), '-c', str(main)] + (['-t'] if operation == 'test' else ['-s','reload'])
    try:
        subprocess.run(args, capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise MountError('NGINX_'+operation.upper()+'_FAILED') from None


def backend_url(values):
    host = values.get('XUNJIA_HOST', '127.0.0.1')
    try:
        if not re.fullmatch(r'[A-Za-z0-9.:-]+', host) or not 1 <= int(values.get('XUNJIA_PORT', 18770)) <= 65535:
            raise ValueError
        if ':' in host:
            ipaddress.IPv6Address(host)
    except (TypeError, ValueError):
        raise MountError('INVALID_BUSINESS_ENDPOINT') from None
    return common.health_url(values, '')


def configured_backend(prefix, bundle):
    for directory in (prefix,bundle):
        path = Path(directory) / 'config/xunjia.env'
        if path.exists() or path.is_symlink():
            return backend_url(common.read_env(path))
    return DEFAULT_BACKEND


def previously_installed(path, data, backup_root):
    if backup_root is None:
        return False
    root = Path(backup_root)
    if root.resolve() != root:
        raise MountError('NGINX_RECOVERY_PATH_UNPROVEN')
    checksum = digest(data)
    for record in root.glob('mount-*/RESULT.json'):
        if record.resolve() != record or record.stat().st_size > 65536:
            continue
        item = json.loads(record.read_bytes())
        if (item.get('status') == 'XUNJIA_MOUNT_READY' and item.get('config_dir') == str(path.parent)
                and any(f.get('path') == str(path) and f.get('after') == checksum for f in item.get('files', []))):
            return True
    return False


@contextmanager
def rendered_snippets(config, snippets, backend, backup_root):
    """Render business proxy targets while keeping the independent control upstream fixed."""
    snippets = Path(snippets)
    if not backend:
        yield snippets
        return
    current = Path(config) / 'xunjia-locations.conf'
    if current.is_symlink():
        raise MountError('TARGET_SYMLINK_UNREVIEWED')
    installed = current.read_bytes() if current.is_file() else None
    if installed is None and backend == DEFAULT_BACKEND:
        yield snippets
        return
    original = (snippets / LOCATIONS).read_bytes()
    legacy = snippets / LEGACY_LOCATIONS
    old = legacy.read_bytes() if legacy.is_file() else None
    if backend == DEFAULT_BACKEND and installed in (None, original, old):
        yield snippets
        return
    literal = b'proxy_pass ' + DEFAULT_BACKEND.encode('ascii') + b'/;'
    replacement = b'proxy_pass ' + backend.encode('ascii') + b'/;'
    if original.count(literal) != 2:
        raise MountError('BUSINESS_ROUTE_TEMPLATE_UNREVIEWED')
    with TemporaryDirectory(prefix='xunjia-routes-') as temp:
        root = Path(temp)
        desired = original.replace(literal, replacement)
        (root / LOCATIONS).write_bytes(desired)
        shutil.copyfile(snippets / MAP, root / MAP)
        if installed is not None and installed != desired:
            trusted = installed in (original,old) or (old and installed == old.replace(literal,replacement))
            if not trusted and not previously_installed(current, installed, backup_root):
                raise MountError('EXISTING_XUNJIA_SNIPPET_DIFFERS')
            (root / LEGACY_LOCATIONS).write_bytes(installed)
        yield root


def plan(config_dir, snippets, *, backend=None, backup_root=None):
    with rendered_snippets(config_dir, snippets, backend, backup_root) as rendered:
        return frozen.plan(config_dir, rendered)


def apply(config_dir, snippets, backup_root, runner, check, *, persist=None, backend=None):
    with rendered_snippets(config_dir, snippets, backend, backup_root) as rendered:
        site, before, planned = frozen.plan(config_dir, rendered)

        def verify(phase):
            if phase == 'before':
                if site.read_bytes() != before:
                    raise MountError('CONFIG_CHANGED_DURING_PREPARATION')
            elif any(p.is_symlink() or p.read_bytes() != data for p, data in planned.items()):
                # The only permitted change in the shared vhost is the reviewed include.
                raise MountError('CONFIG_CHANGED_DURING_APPLY_NO_OVERWRITE')
            check(phase)

        return frozen.apply(config_dir, rendered, backup_root, runner, verify, persist=persist)


def portal_host(site):
    """Prefer an exact server_name from the reviewed port-80 server block."""
    text = re.sub(rb'#[^\r\n]*', b'', site or b'')
    for values in re.findall(rb'^\s*server_name\s+([^;]+);', text, re.M):
        for value in values.split():
            if re.fullmatch(rb'[a-zA-Z0-9][a-zA-Z0-9.\-]*', value):
                return value.decode('ascii')
    return '127.0.0.1'


class PortalAssets(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.paths = []
        self.feed(body.decode('utf-8', errors='replace'))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'link' and 'stylesheet' in (attrs.get('rel') or '').lower().split():
            path = attrs.get('href')
        elif tag == 'script':
            path = attrs.get('src')
        else:
            return
        if not path or path.startswith('//') or len(self.paths) >= 3 or len(path) > 512:
            return
        parts = urlsplit(path)
        if (parts.scheme or parts.netloc or parts.fragment or '..' in parts.path.split('/')
                or not re.fullmatch(r'/?[A-Za-z0-9._~/-]+\.(css|m?js)', parts.path)
                or not re.fullmatch(r'[A-Za-z0-9_=&.-]*', parts.query)):
            return
        path = '/' + path.lstrip('/')
        if not path.startswith('/xunjia/') and path not in self.paths:
            self.paths.append(path)


def _changing_numbers(first, second):
    """Infer only decimal fields already observed varying before nginx changes."""
    parts = re.split(rb'([0-9]+)',first)
    other = re.split(rb'([0-9]+)',second)
    if len(parts)!=len(other) or parts[::2]!=other[::2] or not any(part.strip() for part in parts[::2]):
        return ()
    return tuple(i for i in range(1,len(parts),2) if parts[i]!=other[i])


def _page_signature(body, changing):
    if not changing:
        return digest(body)
    parts = re.split(rb'([0-9]+)',body)
    for index in changing:
        if index>=len(parts):
            return ''
        parts[index]=b'\x00'
    return digest(b''.join(parts))


class PortalProof(NamedTuple):
    signature: str
    changing: tuple
    assets: dict


def portal_identity(host):
    status, body = http_read('/', host)
    if status != 200:
        raise MountError('SOUTH_BANK_ROOT_UNAVAILABLE')
    assets = {}
    for path in PortalAssets(body).paths:
        try:
            code, data = http_read(path, host)
        except MountError as error:
            if str(error) == 'HTTP_CHECK_TOO_LARGE':
                continue
            raise
        if code != 200:
            raise MountError('SOUTH_BANK_ASSET_UNAVAILABLE')
        assets[path] = digest(data)
    root_hash=digest(body)
    status, sample=http_read('/',host)
    if status!=200:
        raise MountError('SOUTH_BANK_ROOT_UNAVAILABLE')
    changing=_changing_numbers(body,sample) if sample!=body else ()
    if sample!=body and not changing:
        raise MountError('SOUTH_BANK_ROOT_UNPROVEN')
    return root_hash, PortalProof(_page_signature(body,changing), changing, assets)


def verify_portal(host, previous):
    status, body = http_read('/', host)
    if status != 200:
        raise MountError('SOUTH_BANK_ROOT_UNAVAILABLE')
    if _page_signature(body,previous.changing)!=previous.signature:
        raise MountError('SOUTH_BANK_ROOT_CHANGED')
    paths = PortalAssets(body).paths
    for path, checksum in previous.assets.items():
        if path not in paths:
            raise MountError('SOUTH_BANK_ASSET_CHANGED')
        code, data = http_read(path, host)
        if code != 200 or digest(data) != checksum:
            raise MountError('SOUTH_BANK_ASSET_CHANGED')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--prefix', type=Path, default=Path('/home/xunjia'))
    parser.add_argument('--config-dir', type=Path, default=Path('/etc/nginx'))
    args = parser.parse_args()
    prefix = common.safe_prefix(args.prefix)
    config = args.config_dir
    snippets = Path(__file__).resolve().parent
    env_file = prefix / 'config/xunjia.env'
    configured = common.read_env(env_file) if env_file.exists() or env_file.is_symlink() else {}
    values = common.effective_env(configured, prefix, prefix / 'app')
    backend = backend_url(values)
    site, before, files = plan(config, snippets, backend=backend, backup_root=prefix/'state/nginx-mount')
    if not args.apply:
        print(json.dumps({'status':'CHECK_ONLY','site':str(site),'changes':[str(p) for p,data in files.items() if not p.exists() or p.read_bytes()!=data]}))
        return
    if os.geteuid() != 0:
        raise MountError('ROOT_REQUIRED_FOR_NGINX_CONFIG')
    if __package__:
        from .common import verify_bundle
    else:
        from common import verify_bundle
    expected = verify_bundle(snippets.parent)['frontend_build']
    binary = running_nginx(config)
    local = Path(os.path.join(values['XUNJIA_WEB_DIST'], 'assets/build-version.json'))
    current = json.loads(local.read_text())
    keys = ('version','source_hash')
    if any(current.get(k) != expected[k] for k in keys):
        raise MountError('INSTALL_THIS_FRONTEND_BEFORE_MOUNTING')
    host = portal_host(before)
    portal_proof = None

    def check(phase):
        nonlocal portal_proof
        if phase == 'before':
            _, portal_proof = portal_identity(host)
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(backend + '/assets/build-version.json',timeout=8) as response:
                direct = json.load(response)
                if any(direct.get(k) != expected[k] for k in keys):
                    raise MountError('BACKEND_FRONTEND_VERSION_MISMATCH')
            return
        deadline = time.monotonic() + 12
        while True:
            try:
                verify_portal(host, portal_proof)
                actual = json.loads(http_read('/xunjia/assets/build-version.json',host)[1])
                if all(actual.get(k) == expected[k] for k in keys):
                    return
            except MountError:
                raise
            except (OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise MountError('PREFIX_HTTP_CHECK_FAILED')
            time.sleep(.5)

    result = apply(config,snippets,prefix/'state/nginx-mount',lambda op:nginx_run(binary,config/'nginx.conf',op),
                   check, backend=backend)
    print(json.dumps(result))


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main()
    except Exception as exc:
        code=str(exc) if isinstance(exc,MountError) and re.fullmatch('[A-Z0-9_]+',str(exc)) else 'CHECK_FAILED_'+type(exc).__name__
        print(code)
        raise SystemExit(2)
