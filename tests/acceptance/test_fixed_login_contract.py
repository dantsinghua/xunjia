"""External authentication behavior, using a private site and synthetic identities."""
import hashlib
import os
import secrets
import shlex
import time

import pytest
from fastapi.testclient import TestClient

from deploy.upgrade_daemon import create_app as control_app
from server.app import create_app


FIXED = "/api/auth/fixed-login"
ME = "/api/auth/me"
CONFIG = "/api/auth/sso-config"
UPGRADE = "/api/system/upgrade"
UID = "qa-fixed"
NAME = "联调验收员"


def verifier(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)
    return f"v1${salt.hex()}${digest.hex()}"


@pytest.fixture
def site(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("XUNJIA_", "QB_")):
            monkeypatch.delenv(key)
    prefix = tmp_path / "site"
    config = prefix / "config"
    config.mkdir(mode=0o700, parents=True)
    env_file = config / "xunjia.env"
    common = {
        "XUNJIA_SSO_SECRET": secrets.token_hex(24),
        "XUNJIA_AUTH_SECRET": secrets.token_hex(32),
        "XUNJIA_DEV_USER_NAME": UID,
        "XUNJIA_DEV_NICK_NAME": NAME,
        "XUNJIA_STATE_DIR": str(prefix / "state"),
        "XUNJIA_BUSINESS_SERVICE": "1",
        "QB_CONFIG_DIR": str(config / "qb"),
    }

    def configure(credential="", **overrides):
        values = dict(common, XUNJIA_FIXED_LOGIN_CREDENTIAL=credential)
        values.update(overrides)
        for key, value in values.items():
            monkeypatch.setenv(key, value)
        env_file.write_text("".join(f"{k}={shlex.quote(v)}\n" for k, v in values.items()))
        env_file.chmod(0o600)
        return TestClient(create_app(database_url="sqlite:///:memory:", enable_background=False))

    return configure, prefix, common


def portal_login(client, common, display_name=NAME):
    # The portal and the fixed account can have the same user ID.
    ts = str(int(time.time()))
    sign = hashlib.md5(f"{UID}|{display_name}|{ts}|{common['XUNJIA_SSO_SECRET']}".encode()).hexdigest()
    proof = {"userName": UID, "nickName": display_name, "ts": ts, "sign": sign}
    response = client.post("/api/auth/business-sso", json=proof)
    assert response.status_code == 200
    return proof, {"Authorization": "Bearer " + response.json()["token"]}


def fixed_login(client, password):
    response = client.post(FIXED, json={"password": password})
    assert response.status_code == 200
    data = response.json()
    assert (data["user_id"], data["display_name"]) == (UID, NAME)
    return {"Authorization": "Bearer " + data["token"]}


def test_fixed_login_publishes_only_display_name_and_authenticates_fixed_identity(site):
    configure, _, common = site
    password = secrets.token_hex(16)
    credential = verifier(password)
    with configure(credential) as client:
        response = client.get(CONFIG)
        config = response.json()
        assert config["fixed_login"] is True and config["fixed_display_name"] == NAME
        assert {key for key in config if key.startswith("fixed_")} == {"fixed_login", "fixed_display_name"}
        assert config["dev_login"] is False
        assert all(value not in response.text for value in (UID, password, credential, common["XUNJIA_SSO_SECRET"], common["XUNJIA_AUTH_SECRET"]))
        for body in ({"password": common["XUNJIA_SSO_SECRET"]},
                     {"password": password, "userName": "qa-other"},
                     {"password": password, "nickName": "另一个显示名"}):
            denied = client.post(FIXED, json=body)
            assert 400 <= denied.status_code < 500 and "token" not in denied.json()
        session = fixed_login(client, password)
        me = client.get(ME, headers=session).json()["data"]
        assert (me["user_id"], me["display_name"]) == (UID, NAME)
        assert "no-store" in response.headers["cache-control"]


@pytest.mark.parametrize("condition", [
    "default", "invalid_verifier", "missing_id", "missing_name", "shared_portal", "shared_session",
])
def test_incomplete_fixed_configuration_preserves_portal_login(site, condition):
    configure, _, common = site
    password = {"shared_portal": common["XUNJIA_SSO_SECRET"],
                "shared_session": common["XUNJIA_AUTH_SECRET"]}.get(condition, secrets.token_hex(16))
    credential = {"default": "", "invalid_verifier": "v1$invalid"}.get(condition)
    if credential is None:
        credential = verifier(password)
    overrides = {"missing_id": {"XUNJIA_DEV_USER_NAME": ""},
                 "missing_name": {"XUNJIA_DEV_NICK_NAME": ""}}.get(condition, {})
    with configure(credential, **overrides) as client:
        config = client.get(CONFIG).json()
        assert config["fixed_login"] is False and not config.get("fixed_display_name")
        denied = client.post(FIXED, json={"password": password})
        assert denied.status_code in (401, 403, 404, 503) and "token" not in denied.json()
        _, portal = portal_login(client, common)
        assert client.get(ME, headers=portal).status_code == 200


def test_old_development_mode_remains_forbidden_on_managed_service(site):
    configure, _, _ = site
    with pytest.raises(ValueError, match="MANAGED_DEV_LOGIN_FORBIDDEN"):
        configure(verifier(secrets.token_hex(16)), XUNJIA_AUTH_DEV_LOGIN="1")


def test_fixed_attempt_quota_does_not_lock_the_portal(site):
    configure, _, common = site
    password = secrets.token_hex(16)
    with configure(verifier(password)) as client:
        for _ in range(5):
            assert client.post(FIXED, json={"password": "incorrect"}).status_code == 401
        assert client.post(FIXED, json={"password": password}).status_code == 429
        _, portal = portal_login(client, common)
        assert client.get(ME, headers=portal).status_code == 200


def test_logout_and_configuration_changes_apply_to_both_services(site):
    configure, prefix, common = site
    old_password, new_password = secrets.token_hex(16), secrets.token_hex(16)
    with configure(verifier(old_password)) as business, TestClient(control_app(prefix, background=False)) as controller:
        fixed = fixed_login(business, old_password)
        other = fixed_login(business, old_password)
        proof, portal = portal_login(business, common)
        assert controller.post("/api/auth/sso", json=proof).status_code == 401
        for token in (fixed, other, portal):
            assert controller.get(UPGRADE, headers=token).status_code == 200
        _, second_portal = portal_login(business, common, "第二个门户会话")
        assert business.post("/api/auth/logout", headers=second_portal).status_code == 200
        assert controller.get(UPGRADE, headers=second_portal).status_code == 401
        assert business.get(ME, headers=fixed).status_code == 200
        assert business.post("/api/auth/logout", headers=fixed).status_code == 200
        assert business.get(ME, headers=fixed).status_code == 401
        assert controller.get(UPGRADE, headers=fixed).status_code == 401
        assert business.get(ME, headers=portal).status_code == 200
        assert business.get(ME, headers=other).status_code == 200

        with configure(verifier(new_password)) as rotated:
            assert rotated.post(FIXED, json={"password": old_password}).status_code == 401
            new_fixed = fixed_login(rotated, new_password)
            assert rotated.get(ME, headers=other).status_code == 401
            assert controller.get(UPGRADE, headers=other).status_code == 401
            assert controller.get(UPGRADE, headers=new_fixed).status_code == 200
            assert rotated.get(ME, headers=portal).status_code == 200
        with configure() as disabled:
            assert disabled.get(ME, headers=new_fixed).status_code == 401
            assert controller.get(UPGRADE, headers=new_fixed).status_code == 401
            assert disabled.get(ME, headers=portal).status_code == 200
            assert controller.get(UPGRADE, headers=portal).status_code == 200
