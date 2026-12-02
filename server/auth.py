"""Portal-compatible SSO and application-specific signed sessions."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
import uuid
from typing import Callable


@dataclass(frozen=True)
class AuthConfig:
    sso_secret: str = field(default="", repr=False)
    session_secret: str = field(default="", repr=False)
    token_ttl_seconds: int = 86400
    sso_skew_seconds: int = 60
    clock: Callable[[], float] = field(default=time.time, repr=False)

    dev_login: bool = False
    dev_user_name: str = ""
    dev_nick_name: str = ""
    # Both serving processes require the same absolute persistent state root.
    state_dir: str = ""
    fixed_login_credential: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "AuthConfig":
        dev = os.environ.get("XUNJIA_AUTH_DEV_LOGIN", "0").strip().lower()
        if dev not in ("0", "1", "false", "true"):
            raise ValueError("XUNJIA_AUTH_DEV_LOGIN must be 0/1 or false/true")
        return cls(
            sso_secret=os.environ.get("XUNJIA_SSO_SECRET", ""),
            session_secret=os.environ.get("XUNJIA_AUTH_SECRET", ""),
            dev_login=dev in ("1", "true"),
            dev_user_name=os.environ.get("XUNJIA_DEV_USER_NAME", ""),
            dev_nick_name=os.environ.get("XUNJIA_DEV_NICK_NAME", ""),
            state_dir=os.environ.get("XUNJIA_STATE_DIR", "").strip(),
            fixed_login_credential=os.environ.get("XUNJIA_FIXED_LOGIN_CREDENTIAL", ""),
        )


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    display_name: str


class AuthError(ValueError):
    pass


_FIXED_CREDENTIAL = re.compile(r"v1\$([0-9a-fA-F]{32})\$([0-9a-fA-F]{64})")
_FIXED_PASSWORD_ROUNDS = 600000


def _fixed_password_bytes(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 128 or not password.strip():
        return None
    try:
        return password.encode("utf-8")
    except UnicodeEncodeError:
        return None


def encode_fixed_password(password: str, *, sso_secret: str, session_secret: str) -> str:
    raw = _fixed_password_bytes(password)
    if raw is None:
        raise ValueError("FIXED_LOGIN_PASSWORD_INVALID")
    if any(hmac.compare_digest(raw, secret.encode()) for secret in (sso_secret, session_secret)):
        raise ValueError("FIXED_LOGIN_PASSWORD_REUSED")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", raw, salt, _FIXED_PASSWORD_ROUNDS)
    return f"v1${salt.hex()}${digest.hex()}"


def fixed_password_matches(password: str, credential: str) -> bool:
    raw = _fixed_password_bytes(password)
    match = _FIXED_CREDENTIAL.fullmatch(credential) if isinstance(credential, str) else None
    if raw is None or match is None:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", raw, bytes.fromhex(match[1]), _FIXED_PASSWORD_ROUNDS)
    return hmac.compare_digest(digest, bytes.fromhex(match[2]))


def fixed_login_identity(user_name: str, nick_name: str) -> AuthUser | None:
    for value in (user_name, nick_name):
        if (not isinstance(value, str) or not 1 <= len(value) <= 160 or value != value.strip()
                or not value.isprintable() or "|" in value):
            return None
    return None if user_name == "*" else AuthUser(user_name, nick_name)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


_alert_times = {}
_alert_lock = threading.Lock()


def _ledger_alert(code):
    with _alert_lock:
        now = time.monotonic()
        if code in _alert_times and now - _alert_times[code] < 60:return
        _alert_times[code] = now
    logging.getLogger(__name__).warning("%s",code)


class AuthLedgerUnavailable(RuntimeError):
    code = "AUTH_LEDGER_UNAVAILABLE"
    hint = "登录记录暂不可用，请稍后重试"


class _UsageLedger:
    """The locked commit digest selects the one generation permitted for recovery."""
    _seal = b'xunjia-auth-ledger-v1\n'

    def __init__(self, path: Path, clock, *, managed=False, role=None):
        self.path, self.clock, self.managed = path, clock, managed
        self._lock = threading.Lock()
        self._loaded = False
        self._verified = None
        if role not in (None,'business','control'):raise ValueError('AUTH_WRITER_ROLE_INVALID')
        self.role=role
        self._witness=None

    @contextmanager
    def _directory(self, *, create=False):
        """Pin the directory itself for readers and writers from both services."""
        path=self.path.parent
        base_flags = os.O_DIRECTORY | os.O_NOFOLLOW
        read_flags = os.O_RDONLY | base_flags
        # A managed prefix grants the business account search permission only.
        search_flags = getattr(os, 'O_PATH', getattr(os, 'O_SEARCH', os.O_RDONLY)) | base_flags
        directory = os.open(path.anchor, search_flags)
        try:
            for i, part in enumerate(path.parts[1:], 1):
                if part=='..':
                    raise ValueError('AUTH_DIRECTORY_INVALID')
                flags = read_flags if i == len(path.parts)-1 else search_flags
                try:
                    child=os.open(part,flags,dir_fd=directory)
                except FileNotFoundError:
                    if not create:
                        raise
                    parent = os.open('.', read_flags, dir_fd=directory)
                    try:
                        os.mkdir(part,0o700,dir_fd=parent)
                        os.fsync(parent)
                    except FileExistsError:
                        pass
                    finally:
                        os.close(parent)
                    child=os.open(part,flags,dir_fd=directory)
                os.close(directory)
                directory=child
            yield directory
        finally:
            os.close(directory)

    @staticmethod
    def _create_file(directory, name):
        fd=os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            # The controller may be root, the business service owns the private auth directory.
            owner=os.fstat(directory)
            if os.geteuid()==0 and owner.st_uid!=0:
                os.fchown(fd,owner.st_uid,owner.st_gid)
            return fd
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _file_status(fd, directory):
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != 0o600
                or st.st_uid != os.fstat(directory).st_uid):
            raise AuthLedgerUnavailable()
        return st

    def _read(self, directory, name):
        try:
            fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd,'rb') as f:
            self._file_status(fd,directory)
            return f.read()

    @staticmethod
    def _entries(raw):
        if raw is None:
            return None
        try:
            entries=json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return None
        if not isinstance(entries,dict) or any(
                type(v) not in (int,float) or not math.isfinite(v) for v in entries.values()):
            return None
        return entries

    def _write(self, directory, name, raw):
        temp='.session-'+uuid.uuid4().hex
        fd=self._create_file(directory,temp)
        try:
            with os.fdopen(fd,'wb') as target:
                target.write(raw)
                target.flush()
                os.fsync(fd)
            os.replace(temp,name,src_dir_fd=directory,dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:os.unlink(temp,dir_fd=directory)
            except FileNotFoundError:pass

    @contextmanager
    def _locked(self):
        name=self.path.with_suffix('.lock').name
        try:
            with self._lock, self._directory(create=not self._loaded) as directory:
                if not self._loaded:fcntl.flock(directory,fcntl.LOCK_EX)
                # The controller cannot use its root privileges to bless files that
                # would be unavailable to the business account sharing this lock.
                d=os.fstat(directory)
                if d.st_mode & 0o077 or d.st_mode & 0o700 != 0o700:
                    raise AuthLedgerUnavailable()
                created=False
                try:
                    fd=os.open(name,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
                except FileNotFoundError:
                    if self._loaded or self.managed or os.listdir(directory):
                        raise AuthLedgerUnavailable() from None
                    try:
                        fd=self._create_file(directory,name)
                        created=True
                    except FileExistsError:
                        fd=os.open(name,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
                try:
                    before=self._file_status(fd,directory)
                    fcntl.flock(fd,fcntl.LOCK_EX)
                    current=os.stat(name,dir_fd=directory,follow_symlinks=False)
                    if (before.st_dev,before.st_ino)!=(current.st_dev,current.st_ino):
                        raise AuthLedgerUnavailable()
                    yield directory,fd,created
                finally:
                    os.close(fd)
        except AuthLedgerUnavailable:
            _ledger_alert(AuthLedgerUnavailable.code)
            raise
        except (OSError, ValueError, OverflowError) as exc:
            _ledger_alert(AuthLedgerUnavailable.code)
            raise AuthLedgerUnavailable() from exc

    def _writers(self,directory):
        """A stopped/rolled-back legacy role leaves no live flock. Its next upgraded process gets a new ID."""
        if not self.managed:return None
        if self.role and self._witness is None:
            name='session-writer.'+self.role
            try:fd=self._create_file(directory,name)
            except FileExistsError:fd=os.open(name,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            handle=os.fdopen(fd,'r+b',buffering=0)
            try:
                self._file_status(fd,directory)
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:pass
                else:
                    nonce=uuid.uuid4().hex.encode()
                    if os.pwrite(fd,nonce,0)!=len(nonce):raise AuthLedgerUnavailable()
                    os.ftruncate(fd,len(nonce));os.fsync(fd)
                fcntl.flock(fd,fcntl.LOCK_SH)
                self._witness=handle
            except BaseException:
                handle.close()
                raise
        pair=[]
        for role in ('business','control'):
            name='session-writer.'+role
            try:fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
            except FileNotFoundError:return None
            with os.fdopen(fd,'rb') as role_file:
                self._file_status(fd,directory)
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    nonce=role_file.read(33)
                    if not re.fullmatch(b'[0-9a-f]{32}',nonce):raise AuthLedgerUnavailable()
                    pair.append(nonce.decode())
                else:return None
        return pair

    @staticmethod
    def _head(raw,writers):
        return json.dumps({'digest':hashlib.sha256(raw).hexdigest(),'writers':writers},sort_keys=True).encode()

    def _record_head(self,directory,fd,head):
        self._write(directory,'session-ledger.head',head)
        seal=self._seal+hashlib.sha256(head).hexdigest().encode()+b'\n'+head
        if os.pwrite(fd,seal,0)!=len(seal):raise AuthLedgerUnavailable()
        os.ftruncate(fd,len(seal));os.fsync(fd)

    def _commit(self, directory, fd, entries, writers):
        raw=json.dumps(entries,sort_keys=True,allow_nan=False).encode()
        # A crash before the head moves leaves the previous primary authoritative.
        # A crash after the move leaves the new mirror authoritative.
        self._write(directory,'session-ledger.mirror',raw)
        self._record_head(directory,fd,self._head(raw,writers))
        self._write(directory,self.path.name,raw)

    def _current(self, directory, fd, created):
        disk_head=self._read(directory,'session-ledger.head')
        primary=self._read(directory,self.path.name)
        mirror=self._read(directory,'session-ledger.mirror')
        writers=self._writers(directory)
        seal=os.pread(fd,1024,0)
        if seal:
            checksum,sep,head=seal.removeprefix(self._seal).partition(b'\n')
            if not seal.startswith(self._seal) or not sep or hashlib.sha256(head).hexdigest().encode()!=checksum:
                raise AuthLedgerUnavailable()
        else:
            if disk_head is not None:raise AuthLedgerUnavailable()
            head=None
        if (self._verified is not None and head and disk_head==head and primary is not None and primary==mirror
                and self._verified[:3]==(head,primary,writers)):
            return self._verified[3]
        if head is None:
            if seal or self._loaded or (mirror is not None and
                    (primary is None or self._entries(primary)!=self._entries(mirror))):
                raise AuthLedgerUnavailable()
            entries=self._entries(primary)
            if entries is None:
                # An existing lock identifies an earlier installation even when
                # the old JSON was deleted. A fresh managed site must be provisioned.
                if primary is not None or not created or self.managed:
                    raise AuthLedgerUnavailable()
                entries={}
            self._commit(directory,fd,entries,writers)
        else:
            try:info=json.loads(head)
            except (ValueError,UnicodeError,RecursionError):raise AuthLedgerUnavailable() from None
            if (not isinstance(info,dict) or set(info)!={'digest','writers'} or
                    not isinstance(info['digest'],str) or not re.fullmatch('[0-9a-f]{64}',info['digest'])):
                raise AuthLedgerUnavailable()
            certified=info['writers']
            if certified is not None and (not isinstance(certified,list) or len(certified)!=2 or
                    any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{32}',v) for v in certified)):
                raise AuthLedgerUnavailable()
            matches=lambda raw: raw is not None and hashlib.sha256(raw).hexdigest()==info['digest']
            trusted=primary if matches(primary) else mirror if matches(mirror) else None
            entries=self._entries(trusted)
            if entries is None:
                raise AuthLedgerUnavailable()
            if disk_head!=head:self._write(directory,'session-ledger.head',head)
            if primary!=trusted or mirror!=trusted:
                # If an older serving process added revocations to the legacy primary,
                # retain both sets. A stale valid primary can never remove a revocation.
                legacy=self._entries(primary) if not matches(primary) else None
                if self.managed and not matches(primary) and (not writers or writers!=certified):
                    # A legacy writer may have acknowledged a newer, unmirrored revocation.
                    # Only import an intact primary that proves all committed live claims remain.
                    now=self.clock()
                    if legacy is None or not any(exp>entries.get(k,0) for k,exp in legacy.items()) or any(
                            exp>now and legacy.get(k,0)<exp for k,exp in entries.items()):
                        raise AuthLedgerUnavailable()
                if legacy and any(exp>entries.get(key,0) for key,exp in legacy.items()):
                    entries=dict(entries)
                    for key,exp in legacy.items():entries[key]=max(entries.get(key,0),exp)
                    self._commit(directory,fd,entries,writers)
                else:
                    if primary!=trusted:self._write(directory,self.path.name,trusted)
                    if mirror!=trusted:self._write(directory,'session-ledger.mirror',trusted)
                    _ledger_alert('AUTH_LEDGER_REPAIRED')
            if primary==mirror==trusted and certified!=writers and writers is not None:
                self._record_head(directory,fd,self._head(trusted,writers))
        self._loaded=True
        self._verified=(head,primary,writers,entries) if head and primary==mirror and matches(primary) and certified==writers else None
        return entries

    def check(self):
        with self._locked() as args:self._current(*args)

    def contains(self, key):
        with self._locked() as args:return self._current(*args).get(key,0)>self.clock()

    def claim(self, key, until):
        with self._locked() as args:
            entries=self._current(*args)
            now=self.clock()
            if entries.get(key,0)>now:return False
            entries={k:v for k,v in entries.items() if v>now}
            entries[key]=until
            self._commit(args[0],args[1],entries,self._writers(args[0]))
            return True


class AuthService:
    def __init__(self, config: AuthConfig, *, managed=None, allow_degraded=False, role=None):
        self.config = config
        if not config.state_dir or not str(config.state_dir).strip():
            raise ValueError('AUTH_STATE_DIR_REQUIRED')
        root = Path(config.state_dir)
        if not root.is_absolute() or root.parent == root or '..' in root.parts:
            raise ValueError('AUTH_STATE_DIR_INVALID')
        if managed is None:
            prefix = Path(os.environ.get('XUNJIA_PREFIX') or root.parent)
            managed = os.path.lexists(prefix/'current') and (prefix/'config/xunjia.env').is_file()
        self._ledger = _UsageLedger(root / 'auth' / 'session-ledger.json', config.clock, managed=managed, role=role)
        try:self.check_ledger()
        except AuthLedgerUnavailable as exc:
            if not allow_degraded:
                cause=exc.__cause__
                if isinstance(cause,OSError) and cause.filename not in (
                        'session-ledger.json','session-ledger.mirror','session-ledger.head','session-ledger.lock'):
                    raise cause
                raise
        self.fixed_user = None
        self._fixed_key = None
        user = fixed_login_identity(config.dev_user_name, config.dev_nick_name)
        credential = config.fixed_login_credential
        if (self.configured and not config.dev_login and user and isinstance(credential, str)
                and _FIXED_CREDENTIAL.fullmatch(credential)
                and not any(fixed_password_matches(secret, credential)
                            for secret in (config.sso_secret, config.session_secret))):
            # Only a current, identically configured verifier can accept a fixed-account session.
            binding = "\0".join(("fixed-login-v1", credential.lower(), user.user_id, user.display_name))
            self._fixed_key = hmac.digest(config.session_secret.encode(), binding.encode(), "sha256")
            self.fixed_user = user

    @property
    def configured(self) -> bool:
        return bool(self.config.sso_secret) and len(self.config.session_secret.encode()) >= 32

    def check_ledger(self):
        self._ledger.check()

    def verify_sso(self, body: dict) -> AuthUser:
        self.check_ledger()
        if not self.configured:
            raise AuthError("登录服务尚未配置")
        if not isinstance(body,dict) or set(body)!={'userName','nickName','ts','sign'}:
            raise AuthError("登录参数无效")
        uid,name,ts,sign=(body[k] for k in ('userName','nickName','ts','sign'))
        if not isinstance(uid, str) or not isinstance(name, str):
            raise AuthError("登录参数无效")
        uid, name = uid.strip(), name.strip()
        # The portal digest joins fields with "|"; a separator inside a field makes it ambiguous.
        if not uid or len(uid) > 160 or not name or len(name) > 160 or "|" in uid or "|" in name:
            raise AuthError("登录参数无效")
        if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,12}", ts):
            raise AuthError("登录时间无效")
        if abs(self.config.clock() - int(ts)) > self.config.sso_skew_seconds:
            raise AuthError("登录链接已过期，请重新从门户进入")
        if not isinstance(sign, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", sign):
            raise AuthError("登录签名无效")
        expected = hashlib.md5(f"{uid}|{name}|{ts}|{self.config.sso_secret}".encode()).hexdigest()
        if not hmac.compare_digest(expected, sign.lower()):
            raise AuthError("登录签名无效")
        # Past ts+skew the timestamp check rejects the signature on its own.
        if not self._ledger.claim("sso:" + expected, int(ts) + self.config.sso_skew_seconds + 1):
            raise AuthError("登录链接已使用，请重新从门户进入")
        return AuthUser(uid, name)

    @staticmethod
    def _session_mac(encoded: str, key: bytes) -> str:
        return hmac.new(key, encoded.encode(), hashlib.sha256).hexdigest()

    def issue_token(self, user: AuthUser, *, replace: str = "") -> str:
        return self._issue_token(user, self.config.session_secret.encode(), replace)

    def login_fixed(self, password: str, *, replace: str = "") -> tuple[AuthUser, str]:
        self.check_ledger()
        if self.fixed_user is None or not fixed_password_matches(password, self.config.fixed_login_credential):
            raise AuthError("账号或口令无效")
        return self.fixed_user, "f1." + self._issue_token(self.fixed_user, self._fixed_key, replace)

    def _issue_token(self, user: AuthUser, key: bytes, replace: str) -> str:
        if not self.configured:
            raise AuthError("登录服务尚未配置")
        self.check_ledger()
        if replace:
            # Revoke just the browser's previous session before returning a new bearer.
            self.revoke_token(replace)
        payload = {"aud": "xunjia", "sub": user.user_id, "name": user.display_name,
                   "exp": int(self.config.clock()) + self.config.token_ttl_seconds, "v": 1,
                   "jti": uuid.uuid4().hex}
        encoded = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
        return encoded + "." + self._session_mac(encoded, key)

    def _session(self, token: str):
        """Signed, unexpired payload with its revocation key, or None."""
        if not self.configured or not isinstance(token, str) or len(token) > 4096:
            return None
        try:
            fixed = token.startswith("f1.")
            key = self._fixed_key if fixed else self.config.session_secret.encode()
            payload, signature = token.removeprefix("f1.").split(".")
            if key is None or not hmac.compare_digest(signature, self._session_mac(payload, key)):
                return None
            raw = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True)
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("aud") != "xunjia" or data.get("v") != 1:
                return None
            if type(data.get("exp")) is not int or data["exp"] <= self.config.clock():
                return None
            uid, name = data.get("sub"), data.get("name")
            if not isinstance(uid, str) or not uid or len(uid) > 160 or not isinstance(name, str):
                return None
            jti = data.get("jti")
            if not isinstance(jti, str) or not re.fullmatch(r"[0-9a-f]{32}", jti):
                return None
            user = AuthUser(uid, name)
            if fixed and user != self.fixed_user:
                return None
            return user, "jti:" + jti, data["exp"]
        except (ValueError, TypeError, KeyError, UnicodeError):
            return None

    def verify_token(self, token: str) -> AuthUser | None:
        session = self._session(token)
        if session is None:
            self.check_ledger()
            return None
        user, key, _ = session
        return None if self._ledger.contains(key) else user

    def revoke_token(self, token: str) -> bool:
        session = self._session(token)
        if session is None:
            return False
        _, key, expires = session
        self._ledger.claim(key, expires)
        return True


def initialize_new_state(root):
    """Provision only an empty auth directory while both services are offline."""
    root=Path(root)
    if not root.is_absolute() or root.parent==root or '..' in root.parts:
        raise ValueError('AUTH_STATE_DIR_INVALID')
    ledger=_UsageLedger(root/'auth'/'session-ledger.json',time.time)
    with ledger._locked() as args:
        directory,_,created=args
        if not created or set(os.listdir(directory))!={'session-ledger.lock'}:
            raise AuthLedgerUnavailable('AUTH_LEDGER_INITIALIZATION_REFUSED')
        ledger._current(*args)


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='Provision a new, offline authentication state')
    parser.add_argument('--initialize-new-state',type=Path,required=True)
    initialize_new_state(parser.parse_args().initialize_new_state)
