"""Current institutional connection HTTP routes and atomic configuration writes."""
from __future__ import annotations
from fastapi import APIRouter,Body,Depends,Request

from .maintainers import require_maintainer,settings_response
from .upgrade_config_io import atomic_write

def connection_settings_router(settings):
    router = APIRouter(prefix='/api/im/mq-config')

    @router.get('')
    def status(request: Request):
        return settings_response(request,settings.status(request.state.user.user_id))

    @router.put('',dependencies=[Depends(require_maintainer)])
    def save(request: Request, body: dict = Body(default_factory=dict)):
        return settings_response(request,settings.save(request.state.user.user_id,body))

    @router.post('/test',dependencies=[Depends(require_maintainer)])
    def test(request: Request, body: dict = Body(default_factory=dict)):
        return {'ok': True, 'data': settings.test(request.state.user.user_id, body)}
    return router
