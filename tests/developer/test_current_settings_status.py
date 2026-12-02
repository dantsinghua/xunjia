"""The current settings DTO retains the operator's actual permissions after each write."""
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
from server.institution_settings import connection_settings_router
from server.quote_control import quote_router
from server.qt_control import qt_router


def test_settings_actions_keep_server_permission_fields(monkeypatch):
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS','operator')
    app=FastAPI()
    actor='operator'
    @app.middleware('http')
    async def identity(request,call_next):
        request.state.user=SimpleNamespace(user_id=actor)
        return await call_next(request)

    def state(*args):
        return {'revision':'current', 'can_manage':False}
    async def action(*args):
        return state()

    app.include_router(connection_settings_router(SimpleNamespace(status=state,save=state)))
    ctrl=SimpleNamespace(status=state,save=action,start=action,stop=action)
    app.include_router(quote_router(ctrl))
    app.include_router(qt_router(ctrl))
    with TestClient(app) as client:
        for prefix in ('/api/im/mq-config','/api/im/quote','/api/im/qt-quote'):
            before=client.get(prefix).json()['data']
            after=client.put(prefix,json={}).json()['data']
            assert before==after=={'revision':'current','can_manage':True}
        for path in ('/api/im/quote','/api/im/qt-quote'):
            for op in ('start','stop'):
                assert client.post(path+'/'+op,json={}).json()['data']['can_manage'] is True
        actor='reader'
        own=client.put('/api/im/qt-quote',json={'qt_account_ids':['synthetic']})
        assert own.json()['data']['can_manage'] is False
