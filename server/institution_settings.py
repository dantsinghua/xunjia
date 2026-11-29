"""Current institutional connection HTTP routes and atomic configuration writes."""
from __future__ import annotations
from fastapi import APIRouter,Body,Request

from .upgrade_config_io import atomic_write

def connection_settings_router(settings):
    router = APIRouter(prefix='/api/im/mq-config')

    @router.get('')
    def status(request: Request):
        return {'ok': True, 'data': settings.status(request.state.user.user_id)}

    @router.put('')
    def save(request: Request, body: dict = Body(default_factory=dict)):
        return {'ok': True, 'data': settings.save(request.state.user.user_id, body)}

    @router.post('/test')
    def test(request: Request, body: dict = Body(default_factory=dict)):
        return {'ok': True, 'data': settings.test(request.state.user.user_id, body)}
    return router
