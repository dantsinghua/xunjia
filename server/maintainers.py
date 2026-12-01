"""Shared connection settings are changed only by configured maintainers."""
from __future__ import annotations
import os
from fastapi import Request
from deploy.dify_config import can_manage

MAINTAINER_HINT='仅配置维护者可以修改共享连接配置'


def can_manage_request(request):
    user=getattr(request.state,'user',None)
    return can_manage(getattr(user,'user_id',None),os.environ)


def require_maintainer(request:Request):
    # Rendered by the application's PermissionError handler as {'ok':False,'hint':...} with 403.
    if not can_manage_request(request):raise PermissionError(MAINTAINER_HINT)
