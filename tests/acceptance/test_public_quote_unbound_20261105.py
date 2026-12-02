"""Real HTTP/SQLite with synthetic market rows; no live account or transport."""
from tests.market_source_support import public_book, qt_book
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.auth import AuthConfig
from server.market import MarketService
from server.negotiation.application_store import ApplicationStore

OWNER = 'public-unbound-test'
OPTIONAL = ['/api/strategy', '/api/im/inquiry/floor', '/api/im/rfq/status']


@pytest.fixture
def public_desk(tmp_path):
    url = 'sqlite:///' + str(tmp_path / 'public-unbound.sqlite')
    repo = ApplicationStore(url, initialize=True)
    rows = [{'code': '000100.IB', 'name': '独立公共行情合成券', 'bondUniCode': '100',
             'flowId': 7, 'ob': '2.15', 'oo': '2.25', 'tags': []}]
    market = MarketService(repo, public_source=public_book(lambda channel, broker: rows),
        detail_provider=lambda code: {'quotes': [{'channel': '合成经纪商', 'best_bid': 2.15, 'best_ofr': 2.25}],
                                     'trades': [], 'hist': {}, 'intra': {}})
    app = create_app(database_url=url, enable_background=False, market=market,
        auth_config=AuthConfig(sso_secret='synthetic', session_secret='synthetic-public-test-secret-over-32', state_dir=str(tmp_path / "state")))
    with TestClient(app, raise_server_exceptions=False) as client:
        client.headers['Authorization'] = 'Bearer ' + app.state.auth.issue_token(SimpleNamespace(user_id=OWNER, display_name='合成未绑定用户'))
        yield app, client


@pytest.mark.parametrize('path', OPTIONAL)
def test_unbound_optional_read_is_explicit_empty_and_does_not_create_binding(public_desk, path):
    app, client = public_desk
    response = client.get(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['ok'] is True
    data = body['data']
    assert data['bound'] is False
    if path == '/api/strategy':
        assert data['configured'] is False and data['templates'] == []
        assert data['active_template_id'] is None
    else:
        assert data['items'] == []
        if path.endswith('/status'): assert data['sessions'] == []
    assert app.state.repository.binding_for(OWNER) is None
    with pytest.raises(PermissionError): app.state.repository.preferences(OWNER)


def test_unbound_public_list_detail_export_work_but_private_counterparties_stay_forbidden(public_desk):
    _, client = public_desk
    listing = client.get('/api/bonds').json()
    assert listing['ok'] and listing['data'][0]['code'] == '000100.IB'
    detail = client.get('/api/bond/000100.IB')
    assert detail.status_code == 200 and detail.json()['data']['quotes'][0]['best_bid'] == 2.15
    export = client.get('/api/bonds/export')
    assert export.status_code == 200 and export.content.startswith(b'PK')
    assert client.get('/api/monitor/counterparties').status_code == 403


@pytest.mark.parametrize('path,method', [('/api/strategy','preferences'),('/api/im/inquiry/floor','preferences'),('/api/im/rfq/status','group_rows')])
def test_bound_private_read_errors_are_not_replaced_with_empty_success(public_desk, monkeypatch, path, method):
    app, client = public_desk
    app.state.repository.bind_account(OWNER, 'synthetic-account', 'synthetic-workbench')
    def fail(*args, **kwargs): raise RuntimeError('SYNTHETIC_PRIVATE_STORAGE_FAILURE')
    monkeypatch.setattr(app.state.repository, method, fail)
    response = client.get(path)
    assert response.status_code == 500, response.text


@pytest.mark.parametrize('path,body', [
    ('/api/strategy', {'template_id':'personal','step_bp':2}),
    ('/api/im/inquiry/floor', {'codes':['000100.IB'],'kind':'yield','value':2.1}),
    ('/api/im/rfq/preview', {'request_id':'synthetic-preview','items':[{'code':'000100.IB','peer_ids':['synthetic-peer'],'our_side':'BUY','volume_wan':'1000','opening_yield_pct':'2.3','limit_yield_pct':'2.1','step_bp':'2'}]}),
    ('/api/im/rfq/send-direct', {'request_id':'synthetic-direct','items':[{'code':'000100.IB','peer_ids':['synthetic-peer'],'our_side':'BUY','volume_wan':'1000','opening_yield_pct':'2.3','limit_yield_pct':'2.1','step_bp':'2'}]}),
    ('/api/im/rfq/send', {'batch_id':'absent','expected_version':1,'request_id':'synthetic-confirm'}),
])
def test_unbound_personal_writes_preview_and_send_remain_rejected_without_side_effects(public_desk,path,body):
    app, client = public_desk
    def counts():
        with app.state.repository.db.transaction(write=False) as tx:
            return {table:tx.execute('SELECT COUNT(*) AS n FROM '+table).fetchone()['n']
                    for table in ('xj2_binding','xj2_group','xj2_command','xj2_batch')}
    before=counts()
    response=client.post(path,json=body)
    assert response.status_code == (400 if path in ('/api/im/rfq/send-direct','/api/im/rfq/send') else 403), response.text
    if path!='/api/im/rfq/send':assert '绑定' in response.json()['hint']
    if path in ('/api/im/rfq/send-direct','/api/im/rfq/send'):
        assert response.json()['submitted'] is False
        assert response.json()['code']=='SUBMISSION_REJECTED'
    assert counts()==before


@pytest.mark.parametrize('path', OPTIONAL)
def test_bound_but_unconfigured_is_distinct_from_missing_binding(public_desk,path):
    app,client=public_desk
    app.state.repository.bind_account(OWNER,'synthetic-account','synthetic-workbench')
    response=client.get(path)
    assert response.status_code==200,response.text
    assert response.json()['data']['bound'] is True
    if path=='/api/strategy':assert response.json()['data']['configured'] is False


@pytest.mark.parametrize('path', OPTIONAL)
def test_binding_database_failure_is_not_treated_as_missing_binding(public_desk,monkeypatch,path):
    app,client=public_desk
    def fail(*args,**kwargs):raise RuntimeError('SYNTHETIC_BINDING_QUERY_FAILURE')
    monkeypatch.setattr(app.state.repository,'binding_for',fail)
    assert client.get(path).status_code==500


def test_qt_mapping_works_without_im_binding_and_cannot_expose_another_owner(public_desk,tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from server.qt_quotes import QtQuoteBook
    app,client=public_desk
    now=datetime(2026,10,28,10,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    book=QtQuoteBook(tmp_path/'synthetic-private-qt.sqlite',source_id='synthetic',
        account_owners={'qt-synthetic-self':OWNER,'qt-synthetic-other':'other-owner'},clock=lambda:now)
    fields={'MsgType':'S','MarketIndicator':'4','QuoteType':'3','QuoteID':'-10000',
        'NegotiationID':'synthetic-self','OwnQtNO':'qt-synthetic-self','Operator':'2','Side':'y',
        'SecurityID':'000100','Symbol':'合成QT私人券','ExDestination':'XCFE',
        'BidPxType':'1','BidPx':'2.00','BidSize':'10000000','OfferPxType':'1','OfferPx':'2.20','OfferSize':'20000000',
        'BidTradeDate':'20261028','OfrTradeDate':'20261028','BidSettlType':'2','OfrSettlType':'2',
        'TransactTime':'20261028-10:00:00','TransType':'N','Intermediary':'2'}
    book.ingest(fields,event_id='synthetic-1',sequence=1)
    book.ingest({**fields,'NegotiationID':'synthetic-other','OwnQtNO':'qt-synthetic-other','BidPx':'9.99'},event_id='synthetic-2',sequence=2)
    app.state.market.qt_provider=qt_book(book)
    assert app.state.repository.binding_for(OWNER) is None
    response=client.get('/api/bonds',params={'filter':'{"channel":"qt"}'})
    assert response.status_code==200,response.text
    data=response.json()['data']
    assert len(data)==1 and data[0]['qt_fields']['OwnQtNO']=='qt-synthetic-self'
    assert '9.99' not in response.text


@pytest.mark.parametrize('path', OPTIONAL)
def test_optional_means_im_optional_not_authentication_optional(public_desk,path):
    _,client=public_desk
    client.headers.pop('Authorization')
    assert client.get(path).status_code==401
