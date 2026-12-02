"""The business UID may search the managed prefix but may not enumerate it."""
import errno
import hashlib
import os
import stat

import pytest

from server.auth import AuthConfig, AuthError, AuthService


def config(state):
    return AuthConfig(sso_secret="fixture-portal", session_secret="s" * 40,
                      state_dir=str(state), clock=lambda: 100)


@pytest.fixture
def restricted_state(tmp_path, monkeypatch):
    prefix = tmp_path / "managed-prefix"
    state = prefix / "state"
    state.mkdir(parents=True, mode=0o700)
    prefix.chmod(0o100)
    # Privileged CI can bypass DAC. Model only this directory's denied access;
    # ordinary Linux users exercise the real kernel permissions without a mock.
    if os.geteuid() == 0:
        inode = prefix.stat()
        parent = tmp_path.stat()
        original = os.open

        def checked_open(path, flags, mode=0o777, *, dir_fd=None):
            if dir_fd is not None:
                at = os.fstat(dir_fd)
                if os.path.samestat(at, parent) and path == prefix.name and not flags & os.O_PATH:
                    raise PermissionError(errno.EACCES, "directory is search-only")
                if os.path.samestat(at, inode) and not prefix.stat().st_mode & stat.S_IXUSR:
                    raise PermissionError(errno.EACCES, "directory cannot be searched")
            return original(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", checked_open)
    try:
        yield prefix, state
    finally:
        prefix.chmod(0o700)


@pytest.mark.parametrize("preexisting", [False, True])
def test_search_only_prefix_preserves_redemption_and_logout_across_restart(restricted_state, preexisting):
    prefix, state = restricted_state
    auth = state / "auth"
    if preexisting:
        auth.mkdir(mode=0o700)
    service = AuthService(config(state))
    assert stat.S_IMODE(prefix.stat().st_mode) == 0o100
    assert stat.S_IMODE(auth.stat().st_mode) == 0o700
    assert auth.stat().st_uid == os.geteuid()
    body = {"userName": "fixture", "nickName": "Fixture", "ts": "100",
            "sign": hashlib.md5(b"fixture|Fixture|100|fixture-portal").hexdigest()}
    user = service.verify_sso(body)
    revoked, active = service.issue_token(user), service.issue_token(user)
    assert service.revoke_token(revoked)

    reopened = AuthService(config(state))
    assert reopened.verify_token(active) == user
    assert reopened.verify_token(revoked) is None
    with pytest.raises(AuthError):
        reopened.verify_sso(body)
    for name in ("session-ledger.json", "session-ledger.lock"):
        info = (auth / name).stat()
        assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_uid == os.geteuid()


def test_unsearchable_prefix_refuses_startup_without_creating_a_ledger(restricted_state):
    prefix, state = restricted_state
    prefix.chmod(0)
    try:
        with pytest.raises(PermissionError) as failed:
            AuthService(config(state))
        assert failed.value.errno == errno.EACCES
    finally:
        prefix.chmod(0o700)
    assert not (state / "auth").exists()


def test_symlink_in_ancestor_chain_cannot_redirect_ledger_creation(tmp_path):
    destination = tmp_path / "other"
    destination.mkdir()
    link = tmp_path / "linked-prefix"
    link.symlink_to(destination, target_is_directory=True)
    with pytest.raises(OSError) as failed:
        AuthService(config(link / "state"))
    assert failed.value.errno in (errno.ELOOP, errno.ENOTDIR)
    assert list(destination.iterdir()) == []
