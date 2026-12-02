"""Business and upgrade hosts must agree on the one session replaced at login."""
from dataclasses import replace
import hashlib
from time import time

import pytest
from fastapi.testclient import TestClient

from deploy.upgrade_daemon import create_app as control_application
from server.app import create_app
from server.auth import AuthConfig, AuthService, AuthUser, encode_fixed_password


@pytest.mark.parametrize("endpoint", ["/api/auth/business-sso", "/api/auth/sso", "/api/auth/fixed-login"])
def test_successful_exchange_retires_only_presented_session(tmp_path, monkeypatch, endpoint):
    secret, signing, password = "local-suite-portal", "local-session-signing-key" * 2, "local-suite-password"
    state = tmp_path / "auth-state"
    base = AuthConfig(sso_secret=secret, session_secret=signing, state_dir=str(state))
    config = replace(base, dev_user_name="B", dev_nick_name="Trader B",
                     fixed_login_credential=encode_fixed_password(password, sso_secret=secret, session_secret=signing))
    (tmp_path / "config").mkdir()
    setting = tmp_path / "config/xunjia.env"
    setting.write_text(f"XUNJIA_SSO_SECRET={secret}\nXUNJIA_AUTH_SECRET={signing}\nXUNJIA_STATE_DIR={state}\n"
                       f"XUNJIA_DEV_USER_NAME=B\nXUNJIA_DEV_NICK_NAME='Trader B'\n"
                       f"XUNJIA_FIXED_LOGIN_CREDENTIAL={config.fixed_login_credential}\n")
    setting.chmod(0o600)
    monkeypatch.setenv("XUNJIA_STATE_DIR", str(state))
    business = create_app(database_url="sqlite:///:memory:", auth_config=config, enable_background=False)
    control = control_application(tmp_path, background=False)
    auth = AuthService(config)
    previous = auth.issue_token(AuthUser("A", "Trader A"))
    independent = auth.issue_token(AuthUser("A", "Trader A"))
    old_header = {"Authorization": "Bearer " + previous}
    stamp = str(int(time()))
    body = {"userName": "B", "nickName": "Trader B", "ts": stamp,
            "sign": hashlib.md5(f"B|Trader B|{stamp}|{secret}".encode()).hexdigest()}
    if endpoint.endswith("fixed-login"):
        body = {"password": password}
    with TestClient(business) as app, TestClient(control) as recovery:
        issuer = recovery if endpoint == "/api/auth/sso" else app
        assert issuer.post(endpoint, headers=old_header, json={}).status_code in (400, 401)
        assert app.get("/api/auth/me", headers=old_header).status_code == 200
        issued = issuer.post(endpoint, headers=old_header, json=body)
        assert issued.status_code == 200
        new_header = {"Authorization": "Bearer " + issued.json()["token"]}
        assert app.get("/api/auth/me", headers=new_header).json()["data"]["user_id"] == "B"
        assert app.get("/api/auth/me", headers=old_header).status_code == 401
        assert recovery.get("/api/system/upgrade", headers=old_header).status_code == 401
        assert app.get("/api/auth/me", headers={"Authorization": "Bearer " + independent}).status_code == 200
