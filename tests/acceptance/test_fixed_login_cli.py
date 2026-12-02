"""Run privileged operator operations on a private, disposable Linux site."""
import errno
import hashlib
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time


def test_root_fixed_login_operator_workflow():
    root = Path(__file__).resolve().parents[2]
    command = [
        "bwrap", "--unshare-all", "--die-with-parent", "--uid", "0", "--gid", "0",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
        "--tmpfs", "/tmp", "--dir", "/repo",
        "--ro-bind", str(root / "deploy"), "/repo/deploy",
        "--ro-bind", str(root / "server"), "/repo/server",
        "--ro-bind", str(Path(__file__).resolve()), "/probe.py",
        "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--setenv", "PYTHONPATH", "/repo",
        "/usr/bin/python3", "/probe.py",
    ]
    result = subprocess.run(command, capture_output=True, timeout=35)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    unprivileged = command[:-2]
    for option in ("--uid", "--gid"):
        unprivileged[unprivileged.index(option) + 1] = "1000"
    result = subprocess.run([*unprivileged, "/usr/bin/python3", "/repo/deploy/fixed_login.py", "status"],
                            capture_output=True, timeout=10)
    assert result.returncode != 0 and b"RUN_AS_ROOT_ON_SITE" in result.stderr


def run_operator_checks():
    from deploy import fixed_login as op

    class Unit:
        running = True
        quiescent = True

        def active(self):
            return self.running

        def validate(self, *, required):
            assert required

        def assert_quiescent(self):
            if not self.quiescent:
                raise RuntimeError("service changing state")

    def require_failure(operation, code):
        try:
            operation()
        except (ValueError, RuntimeError) as exc:
            assert getattr(exc, "code", str(exc)) == code
        else:
            raise AssertionError(f"Missing refusal: {code}")

    with tempfile.TemporaryDirectory() as folder:
        site = Path(folder)
        (site / "config").mkdir()
        (site / ".business").mkdir()
        release = site / "releases" / "v1"
        (release / "app").mkdir(parents=True)
        (release / "venv").mkdir()
        (site / "current").symlink_to("releases/v1")
        for name in ("app", "venv"):
            (site / name).symlink_to("current/" + name)
        canonical = site / "config/xunjia.env"
        serving = site / ".business/xunjia.env"
        portal = secrets.token_hex(20)
        session = secrets.token_hex(32)
        original = ("\ufeff# site config\r\nXUNJIA_DEV_USER_NAME=qa-fixed\r\n"
                    "XUNJIA_DEV_NICK_NAME='联调验收员'\r\n"
                    f"XUNJIA_SSO_SECRET='{portal}'\r\nXUNJIA_AUTH_SECRET='{session}'\r\n").encode()
        canonical.write_bytes(original)
        canonical.chmod(0o400)
        serving.write_bytes(original)
        serving.chmod(0o400)
        manager = op.Manager(release / "app", site, service=Unit())
        reloads = []

        def mode(manager, values):
            return bool(op.read_env(serving).get(op.CREDENTIAL))

        def reload(manager):
            reloads.append(True)
            new_env = serving.with_suffix(".new")
            new_env.write_bytes(canonical.read_bytes())
            new_env.chmod(0o400)
            new_env.replace(serving)

        def manage(action, *, prompt=None, restart=reload):
            return op.manage(manager, action, mode=mode, reload=restart,
                             **({"prompt": prompt} if prompt is not None else {}))

        def answers(*values):
            iterator = iter(values)
            return lambda _: next(iterator)

        assert manage("status")["fixed_login"] is False
        assert manage("disable")["changed"] is False
        assert canonical.read_bytes() == original
        for password, confirmation, code in [
            (portal, portal, "FIXED_LOGIN_PASSWORD_REUSED"),
            (session, session, "FIXED_LOGIN_PASSWORD_REUSED"),
            ("short", "short", "FIXED_LOGIN_PASSWORD_INVALID"),
            ("a" * 129, "a" * 129, "FIXED_LOGIN_PASSWORD_INVALID"),
            ("isolated-password", "different-password", "FIXED_LOGIN_PASSWORD_MISMATCH"),
        ]:
            require_failure(lambda: manage("enable", prompt=answers(password, confirmation)), code)
            assert canonical.read_bytes() == original and not reloads

        password = secrets.token_hex(16)
        child, terminal = pty.fork()
        if child == 0:
            try:
                result = manage("enable")
                os._exit(0 if result["fixed_login"] is True else 1)
            except Exception as exc:
                os.write(2, ("check:" + type(exc).__name__ + "\n").encode())
                os._exit(2)
        output, sent = b"", 0
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if not select.select([terminal], [], [], max(0, deadline - time.monotonic()))[0]:
                    break
                try:
                    part = os.read(terminal, 2048)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not part:
                    break
                output += part
                if sent < 2 and output.count("：".encode()) > sent:
                    os.write(terminal, password.encode() + b"\n")
                    sent += 1
        finally:
            os.close(terminal)
            _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0 and sent == 2, (
            os.waitstatus_to_exitcode(status), sent, re.findall(rb"check:(\w+)", output))
        assert password.encode() not in output
        result = canonical.read_bytes()
        assert result.startswith(original) and password.encode() not in result
        assert canonical.stat().st_uid == 0 and canonical.stat().st_mode & 0o777 == 0o400
        credential = op.read_env(canonical)[op.CREDENTIAL]
        version, salt, digest = credential.split("$")
        assert version == "v1" and re.fullmatch("[0-9a-f]{32}", salt)
        assert hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex() == digest
        assert manage("status")["fixed_login"] is True
        assert manage("enable", prompt=answers(password, password))["changed"] is False
        assert not reloads and canonical.read_bytes() == result
        new_password = secrets.token_hex(16)
        calls = []

        def fail_first(manager):
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("synthetic failure")
            reload(manager)

        require_failure(lambda: manage("enable", prompt=answers(new_password, new_password),
                                       restart=fail_first), "FIXED_LOGIN_RELOAD_FAILED")
        assert len(calls) == 2 and canonical.read_bytes() == serving.read_bytes() == result
        def failed_reload(manager):
            raise RuntimeError("service reload failed")

        require_failure(lambda: manage("enable", prompt=answers(new_password, new_password),
                                       restart=failed_reload), "FIXED_LOGIN_ROLLBACK_NOT_CONFIRMED")
        assert canonical.read_bytes() == result
        require_failure(lambda: manage("disable", restart=failed_reload), "FIXED_LOGIN_DISABLE_NOT_CONFIRMED")
        assert not op.read_env(canonical).get(op.CREDENTIAL) and mode(manager, {})
        assert manage("disable")["fixed_login"] is False
        assert not op.read_env(canonical).get(op.CREDENTIAL)
        assert not op.read_env(serving).get(op.CREDENTIAL)
        assert manage("disable")["changed"] is False
        manager.service.running = False
        require_failure(lambda: manage("enable", prompt=answers(password, password)),
                        "EXISTING_SERVICE_MUST_BE_RUNNING")
        canonical.chmod(0o600)
        canonical.write_bytes(result)
        manager.service.quiescent = False
        require_failure(lambda: manage("disable"), "FIXED_LOGIN_DISABLE_NOT_CONFIRMED")
        assert not op.read_env(canonical).get(op.CREDENTIAL)
        manager.service.quiescent = True
        assert manage("disable")["fixed_login"] is False
        assert not op.read_env(canonical).get(op.CREDENTIAL)

        layer = release / "app/deploy"
        layer.mkdir()
        (release / "venv/bin").mkdir()
        (release / "venv/bin/python").symlink_to("/usr/bin/python3")
        (layer / "fixed_login.py").symlink_to("/repo/deploy/fixed_login.py")
        shutil.copy("/repo/deploy/fixed-login.sh", layer)
        cli = [str(site / "app/deploy/fixed-login.sh"), "--prefix", str(site)]
        no_tty = subprocess.run([*cli, "enable"], input=b"", capture_output=True, timeout=5)
        assert no_tty.returncode != 0 and b"FIXED_LOGIN_TTY_REQUIRED" in no_tty.stderr
        unexpected = subprocess.run([*cli, "enable", "--password", "fixture"], capture_output=True, timeout=5)
        assert unexpected.returncode != 0


if __name__ == "__main__":
    run_operator_checks()
