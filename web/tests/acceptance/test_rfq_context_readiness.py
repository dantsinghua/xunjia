"""Display the backend admission reason without submitting or retrying a rejected send."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect

from server.channel_readiness import ChannelAdmission
from tests.cutover.test_direct_rfq_send import desk
from test_rfq_direct_send import bridge, ready
from test_rfq_multibond_regression import multibond


@pytest.mark.parametrize('online,confirmed,renewing,expected_code,expected_hint', [
    (True, False, False, 'CONTEXT_NOT_READY', '通道不可用：已选企点号在线，当前发送会话尚未确认，本次未提交'),
    (True, False, True, 'CONTEXT_NOT_READY', '通道不可用：已选企点号在线，当前发送会话尚未确认，仍需采集端确认本次中转凭据，本次未提交'),
    (False, False, True, 'COLLECTOR_NOT_READY', '通道不可用：采集端报告收发未就绪，请检查采集端通道状态；本次未提交'),
    (True, True, False, None, None),
], ids=['online-unconfirmed', 'credentials-awaiting-confirmation', 'offline', 'confirmed'])
def test_direct_send_displays_the_admission_result(multibond, tmp_path, online, confirmed, renewing, expected_code, expected_hint):
    with desk(tmp_path) as (app, client, transport):
        page, modal = ready(multibond)
        bridge(page, client)
        probe = Mock(return_value=0)
        adapter = SimpleNamespace(context_ready=confirmed, transport_renewal_pending=renewing,
                                  outbound=SimpleNamespace(pending=probe))
        institution = SimpleNamespace(configured=True, current_adapter=lambda owner: adapter,
            availability=lambda wb, uid: {'ready': online, 'code': 'READY' if online else 'COLLECTOR_NOT_READY',
                                          'hint': '采集端报告收发未就绪，请检查采集端通道状态'})
        workers = {name: {'running': True} for name in ('inbox', 'dispatch')}
        app.state.inquiry.submit_guard = ChannelAdmission(app.state.inquiry, institution, transport, True, {'workers': workers})
        def commands():
            with app.state.repository.db.transaction(write=False) as tx:
                return tx.execute('SELECT COUNT(*) AS n FROM xj2_command').fetchone()['n']
        before = commands()
        with page.expect_response(lambda response: response.url.endswith('/api/im/rfq/send-direct')) as submitted:
            modal.get_by_test_id('rfq-direct-send').click()
        response = submitted.value
        if expected_code:
            assert response.status == 503
            assert response.json() == {'ok': False, 'code': expected_code, 'submitted': False, 'hint': expected_hint}
            expect(modal.get_by_role('alert')).to_have_text(expected_hint)
            assert commands() == before
            probe.assert_not_called()
        else:
            assert response.status == 200 and response.json()['ok'] is True
            assert commands() == before + 1
            probe.assert_called_once_with()
