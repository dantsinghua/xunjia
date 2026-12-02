"""微信上行设置的真实 API 路由、账号范围与重启回读。仅使用临时库和假后端。"""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from qtrade_agent.api import app as api_routes
from qtrade_agent.ossbox.institution import InstitutionCollectorHost
from tests.conftest import make_rig
from tests.test_institution_dual_end import NOW, endpoints, publish_event


def url(account_id):
    return f"/api/v1/accounts/{account_id}/wechat-uplink"


def headers(client_id):
    return {"Authorization": f"Bearer synthetic-{client_id}"}


def status(response, account_id, enabled):
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["account_id"] == account_id
    assert body["enabled"] is enabled


@pytest.fixture
def local(rig3):
    for account_id, channel in (("wx01", "wechat"), ("wx02", "wechat"), ("qd01", "qidian"), ("qq01", "qq")):
        rig3.store.ensure_account(account_id, channel, state="running",
                                  self_uid="shared-native" if account_id == "wx01" else f"native-{account_id}")
    for client_id, level, scope in (("operator", "admin", ["*"]), ("reader", "read", ["wx01"]),
                                    ("writer", "write", ["wx01"]), ("other", "admin", ["wx02"])):
        rig3.store.upsert_api_client(app_id=client_id, name=client_id, level=level,
                                     token=f"synthetic-{client_id}", allow_accounts=scope)
    with TestClient(rig3.agent.create_api(), client=("127.0.0.1", 40000)) as client:
        yield client


def test_default_close_reopen_and_read_from_new_agent(local, rig3, tmp_path):
    status(local.get(url("wx01"), headers=headers("reader")), "wx01", True)
    status(local.put(url("wx01"), headers=headers("operator"), json={"enabled": False}), "wx01", False)
    status(local.get(url("wx02"), headers=headers("other")), "wx02", True)
    assert rig3.store.get_account("wx01")["state"] == "running"
    assert rig3.store.get_account("wx01")["enabled"] == 1

    reopened = make_rig(tmp_path)
    try:
        with TestClient(reopened.agent.create_api(), client=("127.0.0.1", 40001)) as second:
            status(second.get(url("wx01"), headers=headers("reader")), "wx01", False)
            status(second.put(url("wx01"), headers=headers("operator"), json={"enabled": True}), "wx01", True)
            status(second.get(url("wx01"), headers=headers("reader")), "wx01", True)
    finally:
        reopened.store.close()


@pytest.mark.parametrize("client_id", ["reader", "writer", "other"])
def test_write_requires_admin_and_matching_scope(local, client_id):
    response = local.put(url("wx01"), headers=headers(client_id), json={"enabled": False})
    assert response.status_code == 403
    assert local.get(url("wx01"), headers=headers("other")).status_code == 403
    status(local.get(url("wx01"), headers=headers("reader")), "wx01", True)


@pytest.mark.parametrize("body", [{}, {"enabled": None}, {"enabled": 1}, {"enabled": 0},
                                   {"enabled": "false"}, {"enabled": "true"}, {"enabled": []}])
def test_invalid_body_cannot_change_previously_confirmed_value(local, body):
    status(local.put(url("wx01"), headers=headers("operator"), json={"enabled": False}), "wx01", False)
    rejected = local.put(url("wx01"), headers=headers("operator"), json=body)
    assert rejected.status_code == 400
    status(local.get(url("wx01"), headers=headers("reader")), "wx01", False)


@pytest.mark.parametrize("account_id", ["qq01", "qd01", "wx99"])
def test_only_existing_wechat_accounts_expose_setting(local, account_id):
    for response in (local.get(url(account_id), headers=headers("operator")),
                     local.put(url(account_id), headers=headers("operator"), json={"enabled": False})):
        assert response.status_code == 404
    status(local.get(url("wx01"), headers=headers("reader")), "wx01", True)


@pytest.fixture
def collector(local, rig3, tmp_path, endpoints):
    keys, wire, _, paths, _ = endpoints
    clients = {paths["downlink_path"]: wire.inbound, paths["uplink_path"]: wire.outbound}
    return InstitutionCollectorHost(
        store=rig3.store, bus=rig3.agent.bus, loop=local.portal.call(asyncio.get_running_loop),
        keys=keys, config={"workbench_name": "synthetic"}, settings=SimpleNamespace(workbench_id=wire.binding.workbench_id),
        data_dir=tmp_path, legacy_inbox_disabled=lambda: True, friends_provider=lambda _: [],
        organization_provider=lambda _: {}, clock=lambda: NOW, client_factory=clients.__getitem__,
    )


def test_api_controls_existing_account_transport_and_preserves_pending_event(local, rig3, collector, endpoints, registered_host):
    _, _, service, paths, queues = endpoints
    host = registered_host(collector, rig3.store.get_account('wx01'))
    active_transport = host.bridge.adapters["oss"]
    uplink = queues[paths["uplink_path"]]
    status(local.put(url("wx01"), headers=headers("operator"), json={"enabled": False}), "wx01", False)
    assert publish_event(active_transport) == 1
    assert active_transport.flush_events() == 0
    assert uplink == []

    status(local.put(url("wx01"), headers=headers("operator"), json={"enabled": True}), "wx01", True)
    assert active_transport.flush_events() == 1
    assert active_transport.flush_events() == 0
    [(_, packet)] = uplink
    assert service.codec.unpack(packet)["payload"]["ext_msg_id"] == "native-42"


def test_slot_takeover_cannot_release_another_accounts_held_packets(local, rig3, collector, endpoints, registered_host):
    _, _, service, paths, queues = endpoints
    store = rig3.store
    store.upsert_api_client(app_id="original", name="original", level="admin",
                            token="synthetic-original", allow_accounts=["wx01"])
    store.pool_set("windows", slot_holder="wx01")
    original = registered_host(collector, store.get_account('wx01')).bridge.adapters["oss"]
    status(local.put(url("wx01"), headers=headers("original"), json={"enabled": False}), "wx01", False)
    assert publish_event(original) == 1
    assert store.wechat_slot_release_holder("wx01") == 1
    store.set_account_state("wx01", "stopped")
    store.set_account_state("wx02", "running", self_uid="shared-native")
    store.pool_set("windows", slot_holder="wx02")
    replacement = registered_host(collector, store.get_account('wx02')).bridge.adapters["oss"]

    status(local.get(url("wx02"), headers=headers("other")), "wx02", False)
    assert replacement.flush_events() == 0
    rejected = local.put(url("wx02"), headers=headers("other"), json={"enabled": True})
    assert rejected.status_code == 409
    assert replacement.flush_events() == 0
    assert queues[paths["uplink_path"]] == []

    status(local.put(url("wx01"), headers=headers("original"), json={"enabled": True}), "wx01", True)
    status(local.get(url("wx02"), headers=headers("other")), "wx02", True)
    assert replacement.flush_events() == 1
    assert replacement.flush_events() == 0
    [(_, packet)] = queues[paths["uplink_path"]]
    assert service.codec.unpack(packet)["payload"]["ext_msg_id"] == "native-42"


def test_confirmed_read_waits_for_own_drain_but_another_uid_is_readable(local, rig3, collector, monkeypatch):
    host = collector._make_host(rig3.store.get_account("wx01"))
    read_started = threading.Event()
    confirm = api_routes.confirmed_wechat_uplink

    def observe_read(store, account_id):
        if account_id == "wx01":
            read_started.set()
        return confirm(store, account_id)

    monkeypatch.setattr(api_routes, "confirmed_wechat_uplink", observe_read)
    with ThreadPoolExecutor(max_workers=3) as workers:
        with host.uplink_gate.publication() as admitted:
            assert admitted
            closing = workers.submit(local.put, url("wx01"), headers=headers("operator"), json={"enabled": False})
            deadline = time.monotonic() + 5
            while host.uplink_gate.enabled() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert not host.uplink_gate.enabled()
            pending = workers.submit(local.get, url("wx01"), headers=headers("reader"))
            assert read_started.wait(5)
            independent = workers.submit(local.get, url("wx02"), headers=headers("other"))
            status(independent.result(timeout=5), "wx02", True)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.1)
            assert not closing.done()
        status(closing.result(timeout=5), "wx01", False)
        status(pending.result(timeout=5), "wx01", False)
