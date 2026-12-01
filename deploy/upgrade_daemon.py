"""Persistent upgrade-only HTTP service; no business app or database imports."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from functools import lru_cache
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Request, Body
from fastapi.responses import HTMLResponse, JSONResponse
from server.auth import AuthConfig, AuthService, AuthError
from server.upgrade_control import UpgradeControl, upgrade_router
from deploy.common import read_env, effective_env, safe_prefix


def create_app(prefix, *, background=True):
    prefix = safe_prefix(prefix)
    control = UpgradeControl(prefix)

    async def supervise():
        schedule_migrated = False
        while True:
            if not schedule_migrated:
                try:
                    from server.upgrade_automation import migrate_schedule_defaults
                    await asyncio.to_thread(migrate_schedule_defaults, control.store())
                    schedule_migrated = True
                    app.state.errors.pop('schedule_migration', None)
                except Exception as exc:
                    app.state.errors['schedule_migration'] = type(exc).__name__
            if schedule_migrated:
                await execute('schedule', control.tick)
            await asyncio.sleep(15)

    async def execute(name, operation):
        try:
            await asyncio.to_thread(operation)
            app.state.errors.pop(name, None)
        except Exception as exc:
            app.state.errors[name] = type(exc).__name__
            if name == 'recovery':
                from server.upgrade_diagnostics import event
                try:
                    store = control.store()
                    with store.lock():
                        job = store.latest()
                        if job and job['state'] in ('queued', 'downloading', 'verifying', 'installing', 'unknown'):
                            store.detail(job['id'], phase='recovery', code='UPGRADE_RECOVERY_UNCONFIRMED', health='unverified')
                            event(store, job['id'], 'recovery', 'UPGRADE_RECOVERY_UNCONFIRMED')
                except Exception:
                    pass  # Never hide the HTTP recovery surface on a disk/lock error.

    async def recover_and_report():
        from server.upgrade_automation import scan_logs
        while True:
            await execute('recovery',control.resume)
            await execute('log_delivery',lambda:scan_logs(control))
            await asyncio.sleep(15)

    async def maintain():
        from datetime import datetime
        from server.upgrade_schedule import ZONE
        while True:
            local=datetime.fromtimestamp(time.time(),ZONE)
            # Defer a new sweep close to midnight. Already-running scans have a separate task.
            if (local.hour==23 and local.minute>=50) or (local.hour==0 and local.minute<10):
                await asyncio.sleep(60)
                continue
            await execute('retention',control.maintain)
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(app):
        tasks = [asyncio.create_task(fn()) for fn in (supervise,recover_and_report,maintain)] if background else []
        guard = None
        try:
            if background and (prefix/'.business').is_dir():
                from deploy.business_guard import GuardBroker
                guard=GuardBroker(prefix)
            yield
        finally:
            if guard is not None:guard.close()
            for task in tasks:task.cancel()
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.errors = {}
    app.state.upgrade_control = control

    cached_auth = lru_cache(maxsize=1)(AuthService)

    def load_auth():
        env = read_env(prefix / 'config/xunjia.env')
        # Login remains available when unrelated business/quote configuration is broken.
        paths = effective_env({'XUNJIA_STATE_DIR':env.get('XUNJIA_STATE_DIR','')},prefix,prefix/'app')
        return cached_auth(AuthConfig(sso_secret=env.get('XUNJIA_SSO_SECRET', ''),
                                     session_secret=env.get('XUNJIA_AUTH_SECRET', ''),
                                     state_dir=paths['XUNJIA_STATE_DIR']))

    @app.middleware('http')
    async def authenticate(request: Request, call_next):
        if request.url.path.startswith('/api/system/upgrade'):
            try:
                # Re-read protected local config so rotating sessions takes
                # effect without restarting the control service.
                auth = load_auth()
                token = request.headers.get('authorization', '')
                token = token[7:] if token.startswith('Bearer ') else request.headers.get('x-auth-token', '')
                user = auth.verify_token(token)
            except Exception:
                user = None
            if user is None:
                return JSONResponse({'ok': False, 'message': '登录已过期，请重新从门户进入'}, status_code=401)
            request.state.user = user
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.exception_handler(ValueError)
    async def bad_request(request, exc):
        from server.upgrade_diagnostics import redact
        return JSONResponse({'ok': False, 'message': redact(str(exc))}, status_code=409)

    @app.exception_handler(PermissionError)
    async def forbidden(request, exc):
        return JSONResponse({'ok': False, 'message': '当前登录账号没有升级权限'}, status_code=403)

    @app.get('/health')
    def health():
        return {'ok': True, 'service': 'xunjia-upgrade-control', 'prefix': str(prefix),
                'build_id': json.loads((ROOT / 'VERSION.json').read_text())['build_id']}

    @app.get('/upgrade-recovery', response_class=HTMLResponse)
    def recovery_page():
        return (ROOT / 'deploy/upgrade-recovery.html').read_text()

    @app.post('/api/auth/sso')
    def sso(body: dict = Body(default_factory=dict)):
        try:
            auth = load_auth()
        except (OSError, ValueError, RuntimeError):
            return JSONResponse({'ok': False, 'hint': '登录服务尚未配置'}, status_code=503)
        try:
            user = auth.verify_sso(body)
        except AuthError as exc:
            return JSONResponse({'ok': False, 'hint': str(exc)}, status_code=401 if auth.configured else 503)
        return {'ok': True, 'token': auth.issue_token(user), 'user_id': user.user_id, 'display_name': user.display_name}

    app.include_router(upgrade_router(control))
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    import uvicorn
    uvicorn.run(create_app(args.prefix), host='127.0.0.1', port=18771, access_log=False)
