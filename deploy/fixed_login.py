"""Enable the managed site's fixed account using a separate operator-provisioned password."""
import argparse
import getpass
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from common import DeployError, effective_env, fsync_dir, health_url, read_env, safe_prefix
from manager import Manager, SystemService, run
from server.auth import encode_fixed_password, fixed_login_identity, fixed_password_matches

CREDENTIAL = 'XUNJIA_FIXED_LOGIN_CREDENTIAL'
ENTRY = re.compile(rb'^[ \t]*(?:export[ \t]+)?XUNJIA_FIXED_LOGIN_CREDENTIAL[ \t]*=')


def change_credential(raw, value):
    """Keep every other setting byte-for-byte, including BOM, quotes and line endings."""
    bom = b'\xef\xbb\xbf' if raw.startswith(b'\xef\xbb\xbf') else b''
    raw = raw[len(bom):]
    lines = raw.splitlines(keepends=True)
    assignment = (CREDENTIAL + "='" + value + "'").encode('ascii')
    for i,line in enumerate(lines):
        if ENTRY.match(line):
            body=line.rstrip(b'\r\n')
            comment=body.partition(b'#')[2]
            lines[i]=assignment+(b' #'+comment if b'#' in body else b'')+line[len(body):]
            return bom+b''.join(lines)
    if not value:
        return bom+raw
    end = b'\r\n' if b'\r\n' in raw else b'\n'
    return bom+raw+(end if raw and not raw.endswith(b'\n') else b'')+assignment+end


def replace_env(path, before, after):
    """Commit one key only while the original single-link site file is still current."""
    old=path.lstat()
    if (path.resolve()!=path or not stat.S_ISREG(old.st_mode) or old.st_uid!=0 or old.st_nlink!=1
            or stat.S_IMODE(old.st_mode) not in (0o400,0o600)):
        raise DeployError('FIXED_LOGIN_ENV_UNSAFE')
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.fixed-login-')
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(after)
            stream.flush()
            os.fchown(stream.fileno(),old.st_uid,old.st_gid)
            os.fchmod(stream.fileno(),stat.S_IMODE(old.st_mode))
            os.fsync(stream.fileno())
        if not os.path.samestat(old,path.lstat()) or path.read_bytes()!=before:
            raise DeployError('FIXED_LOGIN_SITE_CHANGED')
        os.replace(name,path)
        fsync_dir(path.parent)
    finally:
        if os.path.lexists(name): os.unlink(name)


def login_mode(manager, values):
    actual=effective_env(values,manager.prefix,manager.prefix/'app')
    url=urlsplit(health_url(actual,'/api/auth/sso-config'))
    conn=http.client.HTTPConnection(url.hostname,url.port,timeout=5)
    try:
        conn.request('GET',url.path)
        response=conn.getresponse(); data=response.read(8193)
        if response.status!=200 or len(data)>8192:raise ValueError
        data=json.loads(data)
        if data.get('ok') is not True or type(data.get('fixed_login')) is not bool:raise ValueError
        return data['fixed_login']
    except (OSError,http.client.HTTPException,ValueError,AttributeError) as exc:
        raise DeployError('FIXED_LOGIN_ENDPOINT_NOT_READY') from exc
    finally:
        conn.close()


def reload_business(manager):
    manager.service.validate(required=True)
    run(['systemctl','restart',manager.service.name],timeout=120)
    manager.verify_installed()


def manage(manager, action, *, prompt=getpass.getpass, mode=login_mode, reload=reload_business):
    if action not in ('enable','disable','status'):
        raise DeployError('FIXED_LOGIN_UNKNOWN_ACTION')
    if manager.current() is None:raise DeployError('NO_MANAGED_RELEASE')
    env=manager.prefix/'config/xunjia.env'
    if env.resolve()!=env:raise DeployError('FIXED_LOGIN_ENV_UNSAFE')
    before=env.read_bytes()
    values=read_env(env)
    user=fixed_login_identity(values.get('XUNJIA_DEV_USER_NAME',''),values.get('XUNJIA_DEV_NICK_NAME',''))
    old=values.get(CREDENTIAL,'')
    if action=='status':
        active=manager.service.active()
        if not active:
            try:manager.service.assert_quiescent()
            except Exception as exc:raise DeployError('FIXED_LOGIN_STATUS_NOT_CONFIRMED') from exc
        return {'configured':bool(old),'running':active,'fixed_login':mode(manager,values) if active else False,
                'account':user.user_id if user else None}
    if action=='enable':
        if not user:raise DeployError('FIXED_LOGIN_ACCOUNT_NOT_CONFIGURED')
        if values.get('XUNJIA_AUTH_DEV_LOGIN','0').strip().lower() not in ('0','false'):
            raise DeployError('MANAGED_DEV_LOGIN_FORBIDDEN')
        if not manager.service.active():raise DeployError('EXISTING_SERVICE_MUST_BE_RUNNING')
        mode(manager,values)  # The installed version must support the endpoint before editing.
        password=prompt('输入新的联调口令（输入不回显）：')
        if password!=prompt('再输入一次联调口令：'):raise DeployError('FIXED_LOGIN_PASSWORD_MISMATCH')
        new=encode_fixed_password(password,sso_secret=values.get('XUNJIA_SSO_SECRET',''),
                                  session_secret=values.get('XUNJIA_AUTH_SECRET',''))
        if fixed_password_matches(password,old):new=old
        del password
    else:
        new=''
    after=change_credential(before,new) if old!=new else before
    result={'fixed_login':bool(new),'account':user.user_id if user else None,'changed':before!=after}
    with manager.lock():
        manager.ensure_idle()
        if env.read_bytes()!=before:raise DeployError('FIXED_LOGIN_SITE_CHANGED')
        if action=='disable':
            # Revoke in the durable config even if the business process cannot answer HTTP.
            if before!=after:replace_env(env,before,after)
            try:
                manager.service.validate(required=True)
                if not manager.service.active():
                    manager.service.assert_quiescent()
                    return result
                if before==after and not mode(manager,values):return result
                reload(manager)
                if mode(manager,values):raise DeployError('FIXED_LOGIN_MODE_MISMATCH')
            except Exception as exc:
                raise DeployError('FIXED_LOGIN_DISABLE_NOT_CONFIRMED') from exc
            result['changed']=True
            return result

        manager.service.validate(required=True)
        if not manager.service.active():raise DeployError('EXISTING_SERVICE_MUST_BE_RUNNING')
        previous_mode=mode(manager,values)
        if before==after and previous_mode:
            live=read_env(manager.prefix/'.business/xunjia.env')
            keys=(CREDENTIAL,'XUNJIA_DEV_USER_NAME','XUNJIA_DEV_NICK_NAME')
            if all(live.get(key,'')==values.get(key,'') for key in keys):return result
        if before!=after:replace_env(env,before,after)
        try:
            reload(manager)
            if not mode(manager,values):raise DeployError('FIXED_LOGIN_MODE_MISMATCH')
        except Exception as exc:
            if before!=after:
                replace_env(env,after,before)
                try:
                    reload(manager)
                    if mode(manager,values)!=previous_mode:raise DeployError('FIXED_LOGIN_MODE_MISMATCH')
                except Exception as rollback:
                    raise DeployError('FIXED_LOGIN_ROLLBACK_NOT_CONFIRMED') from rollback
            raise DeployError('FIXED_LOGIN_RELOAD_FAILED') from exc
        result['changed']=True
        return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('enable','disable','status'))
    parser.add_argument('--prefix',type=Path,default=Path('/home/xunjia'))
    args=parser.parse_args()
    if os.geteuid()!=0:raise DeployError('RUN_AS_ROOT_ON_SITE')
    if args.action=='enable' and not sys.stdin.isatty():raise DeployError('FIXED_LOGIN_TTY_REQUIRED')
    prefix=safe_prefix(args.prefix)
    service=SystemService('xunjia-agent.service',prefix)
    print(json.dumps(manage(Manager(HERE.parent,prefix,service=service),args.action),ensure_ascii=False))


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,RuntimeError,EOFError,KeyboardInterrupt) as exc:
        code=getattr(exc,'code',None) or str(exc)
        print(code if re.fullmatch(r'[A-Z0-9_]{1,100}',code) else 'FIXED_LOGIN_OPERATION_FAILED',file=sys.stderr)
        raise SystemExit(2)
