"""A managed deployment must refuse development login while the old service is intact."""
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from deploy.manager import DeployError, Manager
from server.app import create_app
from server.auth import AuthConfig
from tests.release.test_deployment_contract import setup


def write_config(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = ["XUNJIA_DATABASE_URL=oceanbase://fixture:fixture@localhost/xunjia_business"]
    if value is not None:
        rows.append(f"XUNJIA_AUTH_DEV_LOGIN={value}")
    path.write_text("\n".join(rows) + "\n", encoding="utf8")
    path.chmod(0o600)


def tree_state(root):
    return root.exists(), {
        p.relative_to(root): (("link", p.readlink()) if p.is_symlink()
                              else ("file", p.read_bytes()) if p.is_file() else ("directory", None))
        for p in root.rglob("*")
    }


@pytest.mark.parametrize("location", ["package", "site"])
@pytest.mark.parametrize("value", ["1", " TrUe ", "yes", ""])
def test_managed_candidate_rejects_enabled_or_unknown_dev_login(tmp_path, location, value):
    package, site = tmp_path / "package", tmp_path / "site"
    write_config(package / "config/xunjia.env", value if location == "package" else "0")
    if location == "site":
        write_config(site / "config/xunjia.env", value)
    manager = Manager(package, site, Mock())
    before = tree_state(tmp_path)
    with pytest.raises(DeployError) as refused:
        manager.candidate_config()
    assert refused.value.code == "MANAGED_DEV_LOGIN_FORBIDDEN"
    assert tree_state(tmp_path) == before
    assert manager.service.mock_calls == []


@pytest.mark.parametrize("value", [None, "0", "false", " FALSE "])
def test_closed_or_unset_dev_login_is_valid_for_managed_site(tmp_path, value):
    package, site = tmp_path / "package", tmp_path / "site"
    write_config(package / "config/xunjia.env", "true")
    saved = site / "config/xunjia.env"
    write_config(saved, value)
    before = tree_state(tmp_path)
    source, _ = Manager(package, site, Mock()).candidate_config()
    assert source == saved
    assert tree_state(tmp_path) == before


@pytest.mark.parametrize("operation", ["preflight", "install"])
def test_existing_service_and_release_are_untouched_on_login_preflight_failure(setup, operation):
    manager, service, _, _ = setup
    manager.install()
    if not service.active():
        service.start()
    current = manager.current()
    assert current.is_dir()
    saved = manager.prefix / "config/xunjia.env"
    rows = [line for line in saved.read_text().splitlines() if not line.startswith("XUNJIA_AUTH_DEV_LOGIN=")]
    saved.write_text("\n".join([*rows, "XUNJIA_AUTH_DEV_LOGIN=1"]) + "\n")
    (manager.prefix / "state/operator-data").write_bytes(b"retained")
    before = tree_state(manager.prefix)
    calls = len(service.calls)
    with pytest.raises(DeployError) as refused:
        getattr(manager, operation)()
    assert refused.value.code == "MANAGED_DEV_LOGIN_FORBIDDEN"
    assert tree_state(manager.prefix) == before
    assert manager.current() == current and service.active()
    assert not {"stop", "start"}.intersection(service.calls[calls:])


def test_fresh_install_plan_rejects_dev_login_before_site_changes(tmp_path, monkeypatch):
    from tests.developer.test_fresh_install_impl import fixture

    fresh, manager, values = fixture(tmp_path, monkeypatch)
    values["XUNJIA_AUTH_DEV_LOGIN"] = "true"
    before = tree_state(manager.prefix)
    with pytest.raises(fresh.DeployError) as refused:
        fresh.plan(manager)
    assert refused.value.code == "MANAGED_DEV_LOGIN_FORBIDDEN"
    assert manager.events == []
    assert tree_state(manager.prefix) == before


def test_managed_runtime_rejects_the_same_site_configuration(tmp_path, monkeypatch):
    from deploy import runtime

    app = tmp_path / "site/releases/live/app"
    app.mkdir(parents=True)
    site = tmp_path / "site"
    (app / ".deployment.json").write_text(json.dumps({"prefix": str(site)}))
    write_config(site / "config/xunjia.env", "true")
    monkeypatch.setattr(runtime, "__file__", str(app / "deploy/runtime.py"))
    monkeypatch.delenv("XUNJIA_CONFIG_FILE", raising=False)
    monkeypatch.delenv("XUNJIA_BUSINESS_SERVICE", raising=False)
    before = tree_state(site)
    with pytest.raises(runtime.DeployError) as refused:
        runtime.prepare_launch()
    assert refused.value.code == "MANAGED_DEV_LOGIN_FORBIDDEN"
    assert tree_state(site) == before


def test_unmanaged_source_checkout_retains_development_login(tmp_path, monkeypatch):
    monkeypatch.delenv("XUNJIA_BUSINESS_SERVICE", raising=False)
    auth = AuthConfig(sso_secret="fixture-sso", session_secret="s" * 48,
                      dev_login=True, state_dir=str(tmp_path / "auth"))
    app = create_app(database_url="sqlite:///:memory:", auth_config=auth, enable_background=False)
    with TestClient(app) as client:
        result = client.get("/api/auth/sso-config")
    assert result.status_code == 200
    assert result.json()["dev_login"] is True
