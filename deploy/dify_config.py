"""Dify configuration shared by the standalone launcher and the business API."""
import json
import os
from pathlib import Path
import stat
from urllib.parse import unquote, urlsplit

STAGES = {'analysis': 'XUNJIA_DIFY_ANALYSIS_APP_KEY', 'reply': 'XUNJIA_DIFY_REPLY_APP_KEY'}


def service_url(value, *, api=False):
    if not isinstance(value, str) or len(value) > 1000:
        raise ValueError('工作流地址格式无效')
    value = value.strip().rstrip('/')
    parts = urlsplit(value)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or parts.port == 0):
        raise ValueError('工作流地址须为不含凭据及查询参数的完整 HTTP(S) 地址')
    decoded = unquote(parts.path)
    if (any(ord(c) < 33 or ord(c) == 127 for c in value + decoded) or '\\' in value + decoded
            or any(s in ('.', '..') for s in decoded.split('/')) or '%' in decoded):
        raise ValueError('工作流地址格式无效')
    return value + '/v1' if api and not value.endswith('/v1') else value


def _target(value, api):
    p = urlsplit(service_url(value, api=api))
    return p.scheme, p.hostname, p.port or (443 if p.scheme == 'https' else 80), p.path


def can_manage(user_id, env):
    return bool(user_id and user_id != '*' and user_id in {
        item.strip() for item in env.get('XUNJIA_DIFY_MAINTAINERS', '').split(',') if item.strip()
    })


def check_target(value, old, env, *, api=True):
    """The path is part of the trust boundary for multi-tenant reverse proxies."""
    setting = 'XUNJIA_DIFY_ALLOWED_BASES' if api else 'XUNJIA_QA_ALLOWED_TOOL_BASES'
    configured = [s.strip() for s in env.get(setting, '').split(',') if s.strip()]
    # Existing local provisioning remains valid until an explicit allowlist replaces it.
    allowed = configured or [s for s in (old, env.get('XUNJIA_DIFY_URL') if api else '') if s]
    if _target(value, api) not in {_target(item, api) for item in allowed}:
        raise ValueError('工作流目的地未获部署配置允许')


def target_permitted(value, env, *, api=True):
    if not value:
        return False
    try:
        check_target(value, value, env, api=api)
    except ValueError:
        return False
    return True


def paired_key(new_url, old_url, provided, previous):
    if not isinstance(provided, str) or len(provided) > 512 or any(ord(c) < 33 for c in provided):
        raise ValueError('应用Key格式无效')
    if previous and (not old_url or _target(new_url, True) != _target(old_url, True)) and not provided:
        raise ValueError('变更工作流目的地须显式提供该服务的应用Key')
    return provided or previous


def read_overrides(path):
    if path is None:
        return {}
    path = Path(path)
    if path.absolute() != path.resolve():
        raise ValueError('Dify配置文件权限或路径无效')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 32768:
            raise ValueError('Dify配置文件权限或路径无效')
        data = stream.read(32769)
    if len(data) > 32768:
        raise ValueError('Dify配置格式无效')
    raw = json.loads(data)
    if not isinstance(raw, dict) or set(raw) - STAGES.keys():
        raise ValueError('Dify配置格式无效')
    return raw


def effective_stages(env, overrides):
    result = {}
    for stage, key in STAGES.items():
        raw = overrides.get(stage, {})
        if not isinstance(raw, dict) or set(raw) - {'base_url', 'app_key', 'revision'}:
            raise ValueError('Dify配置格式无效')
        value = {'base_url': env.get('XUNJIA_DIFY_URL', ''), 'app_key': env.get(key, ''), 'revision': '', **raw}
        if any(not isinstance(v, str) for v in value.values()) or len(value['app_key']) > 512 or any(ord(c) < 33 for c in value['app_key']):
            raise ValueError('Dify配置格式无效')
        if value['base_url']:
            value['base_url'] = service_url(value['base_url'], api=True)
        result[stage] = value
    return result


def managed_dify_stages(values, config_dir=None):
    if config_dir is None:
        state = Path(values.get('XUNJIA_STATE_DIR') or '.')
        if values.get('XUNJIA_PREFIX'):
            config_dir = Path(values['XUNJIA_PREFIX']) / 'config'
        elif state.is_absolute() and state.name == 'state':
            config_dir = state.parent / 'config'
    path = Path(config_dir) / 'dify-workflows.json' if config_dir is not None else None
    stages = effective_stages(values, read_overrides(path))
    if any(s['base_url'] and not target_permitted(s['base_url'], values) for s in stages.values()):
        raise ValueError('工作流目的地未获部署配置允许')
    return stages
