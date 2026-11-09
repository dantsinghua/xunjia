"""Business login and recovery login have separate upstream failure domains."""
from pathlib import Path
import re

from fastapi.testclient import TestClient
from tests.acceptance.test_upgrade_recovery_sso_20261102 import make_case, proof

ROOT = Path(__file__).resolve().parents[2]


def test_business_and_recovery_sso_upstreams_are_independent():
    text = (ROOT / 'deploy/nginx-xunjia-locations.conf').read_text()
    blocks = {selector.strip(): body for selector, body in
              re.findall(r'location\s+([^\{]+)\{([^}]+)\}', text)}
    assert '127.0.0.1:18771/api/auth/sso' in blocks['= /xunjia/api/auth/sso']
    assert '= /xunjia/api/auth/business-sso' not in blocks
    assert '127.0.0.1:18770/' in blocks['^~ /xunjia/']
    assert '"/api/auth/business-sso"' in (ROOT / 'web/src/App.vue').read_text()
    assert "fetch('/xunjia/api/auth/sso'" in (ROOT / 'deploy/upgrade-recovery.html').read_text()


def test_recovery_sso_without_business_still_validates_portal_proof(tmp_path):
    case = make_case(tmp_path)
    with TestClient(case.app) as client:
        response = client.post('/api/auth/sso', json=proof())
        assert response.status_code == 200
        assert case.auth.verify_token(response.json()['token']).user_id == 'new-owner'
        bad = proof(); bad['sign'] = '0' * 32
        assert client.post('/api/auth/sso', json=bad).status_code == 401
        assert client.get('/api/system/upgrade').status_code == 401
