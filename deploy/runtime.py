"""Launch the installed release with shared, literal-only configuration."""
from __future__ import annotations
import os
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from common import DeployError, effective_env, load_json, read_env, validate_config

def check_gateway_configuration(app, values):
    if str(app) not in sys.path:
        sys.path.insert(0, str(app))
    from server.upgrade_config_io import institution_config_path, read_private_json
    from relay.site_egress import destination

    explicit = values.get('XUNJIA_INSTITUTION_CONFIG', '')
    try:
        path = institution_config_path(explicit, values['XUNJIA_STATE_DIR'])
        if not path.exists() and not explicit:
            return  # First installation can provision the default connection through the settings page.
        if not path.is_file():
            raise DeployError('INSTITUTION_CONFIG_MISSING')
        settings = read_private_json(path, limit=65536, unsafe=DeployError('INSTITUTION_CONFIG_NOT_PRIVATE'),
                                     flags=os.O_NONBLOCK)
        if not isinstance(settings, dict):
            raise DeployError('INSTITUTION_CONFIG_INVALID')
        if destination(settings.get('base_url', ''), values.get('XUNJIA_EGRESS_GATEWAY', '')):
            from relay.file_gateway_connection import pinned_opener
            if pinned_opener(settings) is not None:
                raise DeployError('EGRESS_OPENER_CONFLICT')
    except (ValueError, OSError) as exc:
        code = getattr(exc, 'code', '')
        if str(exc) in ('INSTITUTION_CONFIG_PATH_MISSING', 'INSTITUTION_CONFIG_PATH_NOT_ABSOLUTE'):
            code = str(exc)
        raise DeployError(code or 'INSTITUTION_CONFIG_INVALID') from exc


def require_managed_login(values):
    """Apply the same login policy before stopping the service and before launching it."""
    if values.get('XUNJIA_AUTH_DEV_LOGIN','0').strip().lower() not in ('0','false'):
        raise DeployError('MANAGED_DEV_LOGIN_FORBIDDEN')


def prepare_launch():
    app=Path(__file__).resolve().parents[1]
    meta=load_json(app/'.deployment.json') if (app/'.deployment.json').is_file() else {}
    prefix=Path(meta.get('prefix') or os.getenv('XUNJIA_PREFIX','/home/xunjia'))
    cfg=Path(os.getenv('XUNJIA_CONFIG_FILE') or prefix/'config/xunjia.env')
    if not cfg.is_file() and not meta:cfg=app/'config/xunjia.env'
    if meta and cfg.resolve()!=(prefix/'config/xunjia.env').resolve():
        raise DeployError('CONFIG_PATH_CONFLICT', 'managed releases must use shared configuration')
    if meta and os.environ.get('XUNJIA_BUSINESS_SERVICE')=='1':
        from business_access import account
        if os.geteuid()!=account()[0]:
            raise DeployError('BUSINESS_SERVICE_IDENTITY_INVALID')
        cfg=prefix/'.business/xunjia.env'
    values=effective_env(read_env(cfg),prefix,app)
    if meta:
        require_managed_login(values)
    missing=validate_config(values,config_dir=prefix/'config' if meta else cfg.parent)
    if 'XUNJIA_DATABASE_URL' in missing:
        raise DeployError('CONFIG_DATABASE_PASSWORD_MISSING')
    if values.get('XUNJIA_RUN_BACKGROUND')=='1':validate_config(values,ready=True,config_dir=prefix/'config' if meta else cfg.parent)
    static=Path(values['XUNJIA_WEB_DIST'])
    if not (static/'index.html').is_file() or not (static/'assets').is_dir():
        raise DeployError('STATIC_ASSETS_MISSING')
    check_gateway_configuration(app, values)
    python=app.parent/'venv/bin/python'
    if not python.is_file():python=prefix/'venv/bin/python'
    if not python.is_file():raise DeployError('RELEASE_PYTHON_MISSING')
    env={k:v for k,v in os.environ.items() if not k.startswith(('XUNJIA_','QB_'))}
    env.update(values)
    if meta and os.environ.get('XUNJIA_BUSINESS_SERVICE')=='1':
        env['XUNJIA_BUSINESS_SERVICE']='1'
    env.update(PYTHONPATH=str(app),PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1')
    args=[str(python),'-m','uvicorn','server.app:create_app','--factory','--workers','1','--timeout-graceful-shutdown','20',
          '--host',values['XUNJIA_HOST'],'--port',values['XUNJIA_PORT']]
    return app,python,args,env

def main():
    app,python,args,env=prepare_launch()
    os.chdir(app)
    os.execve(str(python),args,env)
if __name__=='__main__':
    try:main()
    except DeployError as exc:
        print(str(exc),file=sys.stderr);raise SystemExit(2)
