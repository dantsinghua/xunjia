"""The independent worker must use the same institution route as the deployed app."""
import os
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from relay.file_gateway import FileGatewayClient, GatewayAuth
from relay.site_egress import SiteHTTPSHandler, client_gateway
from server.upgrade_config_io import institution_config_path


def _gateway():
    c = FileGatewayClient('https://its-relay.yingmi.cn', GatewayAuth('sample', b'0' * 16), path='sample',ssl_context=ssl.create_default_context())
    return next(h.gateway for h in c.opener.handlers if isinstance(h, SiteHTTPSHandler))


def test_config_is_shared_for_explicit_or_default_paths(tmp_path):
    assert institution_config_path('', str(tmp_path)) == tmp_path / 'institution-connection.json'
    assert institution_config_path('  /site/file.json  ', '') == Path('/site/file.json')


def test_client_route_stays_with_constructing_task(monkeypatch):
    ambient, updated = '192.0.2.1', '192.0.2.2'
    monkeypatch.setenv('XUNJIA_EGRESS_GATEWAY', ambient)
    barrier = Barrier(2)
    def create(value):
        with client_gateway(value):
            barrier.wait(timeout=5)
            result = _gateway()
            assert os.environ['XUNJIA_EGRESS_GATEWAY'] == ambient
        return result
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(create, (updated, ''))) == [updated, '']
    assert _gateway() == ambient


def test_nested_gateway_context_is_restored_on_failure(monkeypatch):
    monkeypatch.delenv('XUNJIA_EGRESS_GATEWAY', raising=False)
    with client_gateway('192.0.2.7'):
        try:
            with client_gateway(''):
                assert _gateway() == ''
                raise RuntimeError('local operation stopped')
        except RuntimeError:
            pass
        assert _gateway() == '192.0.2.7'
    assert _gateway() == ''

def test_reject_diagnostic_or_wrong_158_queue_before_consumption():
    import pytest
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from server.upgrade_control import validate_channel
    public=Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode('ascii')
    config={'site_id':'yingmi-158','queue':'xjup_158_v1','operators':['operator'],'public_key':public}
    assert validate_channel(config)['queue']=='xjup_158_v1'
    for site,queue in (('yingmi-158','xjup_158_logs'),('yingmi-158','xjup_other'),
                       ('lab','xjup_158_logs'),('lab','xjup_158_v1')):
        with pytest.raises(ValueError,match='UPGRADE_CHANNEL_INVALID'):
            validate_channel({**config,'site_id':site,'queue':queue})
    assert validate_channel({**config,'site_id':'lab','queue':'xjup_lab'})['queue']=='xjup_lab'
