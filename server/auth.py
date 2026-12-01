"""Portal-compatible SSO and application-specific signed sessions."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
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
    # Revoked sessions and redeemed portal signatures survive restarts here; empty keeps them in memory.
    state_dir: str = ""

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
        )


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    display_name: str


class AuthError(ValueError):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class _UsageLedger:
    """Revoked token keys and redeemed SSO signatures, each kept only until its own expiry."""

    def __init__(self, path: Path | None, clock):
        self.path, self.clock = path, clock
        self._lock = threading.Lock()
        self._entries: dict[str, float] = {}
        self._stamp = None

    @contextmanager
    def _directory(self, create):
        """Pin the directory itself for readers and writers from both services."""
        path=self.path.parent.absolute()
        flags=os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory=os.open(path.anchor, flags)
        try:
            for part in path.parts[1:]:
                if part=='..':
                    raise ValueError('AUTH_DIRECTORY_INVALID')
                try:
                    child=os.open(part,flags,dir_fd=directory)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part,0o700,dir_fd=directory)
                        os.fsync(directory)
                    except FileExistsError:
                        pass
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

    def _refresh(self, directory):
        try:
            fd=os.open(self.path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
        except FileNotFoundError:
            self._entries,self._stamp={},None
            return
        with os.fdopen(fd,'rb') as source:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode & 0o077:
                raise ValueError('AUTH_LEDGER_INVALID')
            stamp=(info.st_mtime_ns,info.st_size,info.st_ino)
            if stamp==self._stamp:
                return
            data=json.load(source)
        if not isinstance(data,dict) or any(type(v) not in (int,float) for v in data.values()):
            raise ValueError('AUTH_LEDGER_INVALID')
        self._entries,self._stamp=data,stamp

    def _save(self, directory, entries):
        name='.session-'+uuid.uuid4().hex
        fd=self._create_file(directory,name)
        try:
            with os.fdopen(fd,'w',encoding='utf8') as target:
                json.dump(entries,target,sort_keys=True)
                target.flush()
                os.fsync(fd)
            os.replace(name,self.path.name,src_dir_fd=directory,dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            try:
                os.unlink(name,dir_fd=directory)
            except FileNotFoundError:
                pass
        self._stamp=None
        self._entries=entries

    def contains(self, key: str) -> bool:
        with self._lock:
            if self.path is not None:
                try:
                    with self._directory(False) as directory:
                        self._refresh(directory)
                except FileNotFoundError:
                    self._entries,self._stamp={},None
            return self._entries.get(key,0)>self.clock()

    def _claim(self,key,until,directory=None):
        if directory is not None:
            self._refresh(directory)
        now=self.clock()
        if self._entries.get(key,0)>now:
            return False
        entries={k:v for k,v in self._entries.items() if v>now}
        entries[key]=until
        if directory is None:
            self._entries=entries
        else:
            self._save(directory,entries)
        return True

    def claim(self, key: str, until: float) -> bool:
        with self._lock:
            if self.path is None:
                return self._claim(key,until)
            with self._directory(True) as directory:
                name=self.path.with_suffix('.lock').name
                try:
                    fd=self._create_file(directory,name)
                except FileExistsError:
                    fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
                try:
                    info=os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode & 0o077:
                        raise ValueError('AUTH_LEDGER_INVALID')
                    fcntl.flock(fd,fcntl.LOCK_EX)
                    return self._claim(key,until,directory)
                finally:
                    os.close(fd)


class AuthService:
    def __init__(self, config: AuthConfig):
        self.config = config
        path = Path(config.state_dir) / "auth" / "session-ledger.json" if config.state_dir else None
        self._ledger = _UsageLedger(path, config.clock)

    @property
    def configured(self) -> bool:
        return bool(self.config.sso_secret) and len(self.config.session_secret.encode()) >= 32

    def verify_sso(self, body: dict) -> AuthUser:
        if not self.configured:
            raise AuthError("登录服务尚未配置")
        legacy = body.get("userId") or body.get("user_id")
        uid = legacy or body.get("userName") or body.get("user_name")
        name = body.get("nickName") or body.get("nick_name") or ((body.get("userName") or body.get("user_name")) if legacy else None)
        ts = body.get("ts") if "ts" in body else body.get("timestamp")
        sign = body.get("sign") or body.get("md5") or body.get("sig") or body.get("token")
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

    def _session_mac(self, encoded: str) -> str:
        return hmac.new(self.config.session_secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()

    def issue_token(self, user: AuthUser) -> str:
        if not self.configured:
            raise AuthError("登录服务尚未配置")
        payload = {"aud": "xunjia", "sub": user.user_id, "name": user.display_name,
                   "exp": int(self.config.clock()) + self.config.token_ttl_seconds, "v": 1,
                   "jti": uuid.uuid4().hex}
        encoded = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
        return encoded + "." + self._session_mac(encoded)

    def _session(self, token: str):
        """Signed, unexpired payload with its revocation key, or None."""
        if not self.configured or not isinstance(token, str) or len(token) > 4096:
            return None
        try:
            payload, signature = token.split(".")
            if not hmac.compare_digest(signature, self._session_mac(payload)):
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
            if jti is not None and (not isinstance(jti, str) or not re.fullmatch(r"[0-9a-f]{32}", jti)):
                return None
            # Tokens issued before jti existed are revoked by their signature.
            key = "jti:" + jti if jti else "sig:" + hashlib.sha256(signature.encode()).hexdigest()
            return AuthUser(uid, name), key, data["exp"]
        except (ValueError, TypeError, KeyError, UnicodeError):
            return None

    def verify_token(self, token: str) -> AuthUser | None:
        session = self._session(token)
        if session is None:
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
