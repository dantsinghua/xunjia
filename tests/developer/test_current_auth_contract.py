"""The business API and upgrade controller share one durable portal authentication contract."""
import base64
import hashlib
import hmac
import json
import multiprocessing
import time

import pytest

from deploy.upgrade_daemon import create_app as create_upgrade_app
from server.auth import AuthConfig, AuthError, AuthService, AuthUser


def fixture_config(directory):
    return AuthConfig(sso_secret='isolated-portal', session_secret='isolated-session-' * 3,
                      state_dir=str(directory))


def redeem(directory, proof, result):
    auth = AuthService(fixture_config(directory))
    try:
        result.send(auth.issue_token(auth.verify_sso(proof)))
    except AuthError:
        result.send(None)
    finally:
        result.close()


def check_after_restart(directory, token, result):
    auth = AuthService(fixture_config(directory))
    result.send(auth.verify_token(token) is not None)
    result.close()


def test_portal_proof_claims_once_across_processes_and_logout_survives_restart(tmp_path):
    ctx = multiprocessing.get_context('spawn')
    ts = str(int(time.time()))
    proof = {'userName': 'person', 'nickName': 'display', 'ts': ts,
             'sign': hashlib.md5(f'person|display|{ts}|isolated-portal'.encode()).hexdigest()}
    readers, processes = [], []
    for _ in range(2):
        reader, writer = ctx.Pipe(duplex=False)
        process = ctx.Process(target=redeem, args=(tmp_path, proof, writer))
        process.start()
        writer.close()
        readers.append(reader)
        processes.append(process)
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    results = [reader.recv() for reader in readers]
    for reader in readers:
        reader.close()
    issued = [v for v in results if v is not None]
    assert len(issued) == 1
    token, = issued
    auth = AuthService(fixture_config(tmp_path))
    assert auth.verify_token(token) == AuthUser('person', 'display')
    assert auth.revoke_token(token)
    reader, writer = ctx.Pipe(duplex=False)
    process = ctx.Process(target=check_after_restart, args=(tmp_path, token, writer))
    process.start()
    writer.close()
    process.join(15)
    assert process.exitcode == 0 and reader.recv() is False
    reader.close()


@pytest.mark.parametrize('value', ['', 'relative-directory', '/'])
def test_persistent_directory_must_be_configured_and_absolute(value):
    with pytest.raises(ValueError, match='AUTH_STATE_DIR_'):
        AuthService(fixture_config(value))


def test_startup_checks_ledger_and_rejects_invalid_existing_path(tmp_path):
    (tmp_path/'auth').write_text('not a directory')
    with pytest.raises((ValueError, OSError)):
        AuthService(fixture_config(tmp_path))


def test_upgrade_app_requires_a_valid_shared_directory_before_serving(tmp_path):
    config = tmp_path/'config'
    config.mkdir()
    path = config/'xunjia.env'
    path.write_text('XUNJIA_STATE_DIR=relative-directory\n')
    path.chmod(0o600)
    with pytest.raises(ValueError, match='AUTH_STATE_DIR_'):
        create_upgrade_app(tmp_path, background=False)


def test_only_tokens_with_a_valid_session_identifier_are_accepted(tmp_path):
    auth = AuthService(fixture_config(tmp_path))
    payload = {'v': 1, 'aud': 'xunjia', 'sub': 'person', 'name': 'display', 'exp': int(time.time()) + 60}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode('ascii').rstrip('=')
    signature = hmac.new(auth.config.session_secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    assert auth.verify_token(encoded + '.' + signature) is None
    assert auth.revoke_token(encoded + '.' + signature) is False
