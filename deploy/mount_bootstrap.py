"""Frozen nginx transaction primitives loaded by the control bootstrap; the live CLI is mount_xunjia.py."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import urllib.request

class MountError(ValueError):pass

def digest(data):return hashlib.sha256(data).hexdigest()

def atomic_write(path, data, original=None):
    temp=path.with_name(path.name+'.xunjia-new')
    if temp.exists()or temp.is_symlink():raise MountError('STAGING_FILE_EXISTS')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o644)
    try:
        with os.fdopen(fd,'wb')as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
        if original is not None:
            shutil.copystat(original,temp)
            st=original.stat();os.chown(temp,st.st_uid,st.st_gid)
        os.replace(temp,path)
        parent=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(parent)
        finally:os.close(parent)
    finally:
        if temp.exists():temp.unlink()

def plan(config_dir, snippets, *, previous_locations=None):
    config_dir=Path(config_dir);site=config_dir/'conf.d/njcb.conf';main=config_dir/'nginx.conf'
    for p in (config_dir,config_dir/'conf.d',site,main):
        if p.is_symlink():raise MountError('CONFIG_SYMLINK_UNREVIEWED')
    before=site.read_bytes();text=before.decode('utf-8')
    if not re.search(r'^\s*include\s+'+re.escape(str(config_dir/'conf.d/*.conf'))+r'\s*;',main.read_text(),re.M):
        raise MountError('HTTP_CONFIG_INCLUDE_NOT_CONFIRMED')
    masked=re.sub(r'''"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|#[^\r\n]*''',
                  lambda m:''.join(c if c in '\r\n' else ' ' for c in m[0]),text)
    starts=list(re.finditer(r'\bserver\s*\{',masked))
    if len(starts)!=1 or not re.search(r'^\s*listen\s+(?:80|0\.0\.0\.0:80|\[::\]:80)(?:\s|;)',masked,re.M):
        raise MountError('UNIQUE_EXISTING_PORT80_SITE_REQUIRED')
    if not re.search(r'proxy_pass\s+http://127\.0\.0\.1:8000(?:/)?\s*;',text):
        raise MountError('EXISTING_SOUTH_BANK_UPSTREAM_NOT_CONFIRMED')
    location=config_dir/'xunjia-locations.conf';mapping=config_dir/'conf.d/xunjia-map.conf'
    include='include '+str(location)+';'
    newline='\r\n'if b'\r\n'in before else'\n'
    if include in text:
        if text.count(include)!=1:raise MountError('DUPLICATE_XUNJIA_INCLUDE')
        after=before
    else:
        if '/xunjia'in text:raise MountError('EXISTING_XUNJIA_ROUTE_UNREVIEWED')
        position=starts[0].end();after=(text[:position]+newline+'    '+include+text[position:]).encode('utf-8')
    files={site:after,mapping:Path(snippets,'nginx-xunjia-map.conf').read_bytes(),location:Path(snippets,'nginx-xunjia-locations.conf').read_bytes()}
    for p,data in files.items():
        if p.is_symlink():raise MountError('TARGET_SYMLINK_UNREVIEWED')
        if p!=site and p.exists()and p.read_bytes()!=data:
            if p != location or previous_locations is None or p.read_bytes()!=previous_locations:
                raise MountError('EXISTING_XUNJIA_SNIPPET_DIFFERS')
    return site,before,files

def nginx_run(binary, main, operation):
    args=[str(binary),'-c',str(main),'-t']if operation=='test'else[str(binary),'-c',str(main),'-s','reload']
    try:r=subprocess.run(args,capture_output=True,text=True,timeout=30)
    except (OSError,subprocess.TimeoutExpired):raise MountError('NGINX_'+operation.upper()+'_FAILED')from None
    if r.returncode:raise MountError('NGINX_'+operation.upper()+'_FAILED')

def http_read(path, host):
    request=urllib.request.Request('http://127.0.0.1'+path,headers={'Host':host})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=8)as response:
        data=response.read(2097153)
        if len(data)>2097152:raise MountError('HTTP_CHECK_TOO_LARGE')
        return response.status,data

def durable_record(path, record):
    atomic_write(Path(path), json.dumps(record, sort_keys=True).encode())
    fd = os.open(Path(path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)


def restore_transaction(record, runner, check=None):
    """Validate every owned before/after byte before restoring any nginx file."""
    config = Path(record['config_dir'])
    backup = Path(record['backup'])
    if config.resolve()!=config or backup.resolve()!=backup:
        raise MountError('NGINX_RECOVERY_PATH_UNPROVEN')
    allowed = {config/'conf.d/njcb.conf', config/'conf.d/xunjia-map.conf', config/'xunjia-locations.conf'}
    if {Path(item['path']) for item in record['files']} != allowed:
        raise MountError('NGINX_RECOVERY_FILES_UNPROVEN')
    changes=[]
    for item in record['files']:
        path=Path(item['path'])
        if path.is_symlink() or path.parent.resolve()!=path.parent:
            raise MountError('NGINX_RECOVERY_PATH_UNPROVEN')
        actual=digest(path.read_bytes()) if path.exists() else None
        if actual not in (item['before'],item['after']):
            raise MountError('CONFIG_CHANGED_DURING_APPLY_NO_OVERWRITE')
        saved=None
        if item['before'] is not None:
            source=backup/path.name
            if source.is_symlink() or not source.is_file() or digest(source.read_bytes())!=item['before']:
                raise MountError('NGINX_RECOVERY_BACKUP_INVALID')
            saved=source.read_bytes()
        if actual!=item['before']:changes.append((path,item,saved))
    for path,item,saved in reversed(changes):
        if path.is_symlink() or (digest(path.read_bytes()) if path.exists() else None)!=item['after']:
            raise MountError('CONFIG_CHANGED_DURING_APPLY_NO_OVERWRITE')
        if saved is None:path.unlink()
        else:
            atomic_write(path,saved,backup/path.name)
            os.chmod(path,item['mode']);os.chown(path,item['uid'],item['gid'])
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    runner('test');runner('reload')
    if check is not None:check()
    record['status']='ROLLED_BACK'
    durable_record(backup/'RESULT.json',record)


def apply(config_dir, snippets, backup_root, runner, check, *, persist=None, previous_locations=None):
    site,before,files=plan(config_dir,snippets,previous_locations=previous_locations)
    snapshots={}
    for p,wanted in files.items():
        if p.is_symlink():raise MountError('TARGET_SYMLINK_UNREVIEWED')
        prior=p.read_bytes() if p.exists() else None
        if p==site:
            if prior!=before:raise MountError('CONFIG_CHANGED_DURING_PREPARATION')
        elif prior is not None and prior!=wanted and not (p==Path(config_dir)/'xunjia-locations.conf' and prior==previous_locations):
            raise MountError('EXISTING_XUNJIA_SNIPPET_DIFFERS')
        snapshots[p]=prior
    runner('test')
    check('before')
    if any(p.is_symlink() or (p.read_bytes() if p.exists() else None)!=prior for p,prior in snapshots.items()):
        raise MountError('CONFIG_CHANGED_DURING_PREPARATION')
    backup=Path(backup_root)/('mount-'+str(time.time_ns()));backup.mkdir(parents=True,mode=0o700)
    entries=[]
    for p,data in snapshots.items():
        st=p.stat() if data is not None else None
        if data is not None:
            with (backup/p.name).open('xb') as stream:
                stream.write(data);stream.flush();os.fsync(stream.fileno())
        entries.append({'path':str(p),'before':digest(data)if data is not None else None,
                        'after':digest(files[p]),'mode':st.st_mode&0o777 if st else None,
                        'uid':st.st_uid if st else None,'gid':st.st_gid if st else None})
    record={'site':str(site),'config_dir':str(config_dir),'before_sha256':digest(before),
            'backup':str(backup),'changed_files':[],'files':entries,'status':'PREPARED'}
    durable_record(backup/'RESULT.json',record)
    if persist is not None:persist(record)  # Durable ownership BEFORE the first mutation.
    try:
        for p,data in files.items():
            if (p.read_bytes()if p.exists()else None)!=snapshots[p]:raise MountError('CONFIG_CHANGED_DURING_PREPARATION')
            if snapshots[p]!=data:
                atomic_write(p,data,p if p.exists()else None);record['changed_files'].append(str(p))
        runner('test');runner('reload');check('after')
        record.update(status='XUNJIA_MOUNT_READY',after_sha256=digest(site.read_bytes()))
        durable_record(backup/'RESULT.json',record)
        if persist is not None:persist(record)
        return record
    except Exception:
        restore_transaction(record,runner)
        if persist is not None:persist(record)
        raise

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
