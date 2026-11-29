"""Protected per-stage Dify settings, inherited from existing deployment env."""
import json
import logging
import os
from pathlib import Path
import secrets
import threading
from fastapi import APIRouter,Body,Request,HTTPException
from fastapi.responses import FileResponse
from .qa_workflow import default_config_path,_url
from .upgrade_config_io import atomic_write, config_write_lock
from deploy.dify_config import can_manage, check_target, effective_stages, paired_key, read_overrides, target_permitted
from .negotiation.chatflow import ChatflowClient,FlowUnavailable


class DifySettings:
    def __init__(self,path=None,environ=None):
        candidate=default_config_path()
        self.path=Path(path) if path is not None else candidate.with_name('dify-workflows.json') if candidate else None
        self.env=dict(os.environ if environ is None else environ)

    def load(self):
        return effective_stages(self.env, read_overrides(self.path))

    def status(self,stage):
        if stage not in ('analysis','reply'):raise ValueError('未知Dify流程')
        value=self.load()[stage]
        return {'stage':stage,'available':self.path is not None,'base_url':value['base_url'],
                'app_key_set':bool(value['app_key']),'configured':bool(value['app_key'] and target_permitted(value['base_url'],self.env)),
                'revision':value['revision'],'dsl_version':'0.6.0'}

    def save(self,stage,body,*,actor=None):
        if stage not in ('analysis','reply'):raise ValueError('未知Dify流程')
        if self.path is None:raise ValueError('尚未确定安装目录')
        if not isinstance(body,dict) or set(body)!={'base_url','app_key','expected_revision'}:raise ValueError('配置字段无效')
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if self.path.parent.resolve()!=self.path.parent.absolute():raise ValueError('Dify配置目录无效')
        with config_write_lock(self.path.parent / '.dify-workflows.lock'):
            if actor is not None and not can_manage(actor,self.env):
                raise PermissionError('仅配置维护者可以保存工作流')
            values=read_overrides(self.path)
            old=effective_stages(self.env,values)[stage]
            if body['expected_revision']!=old['revision']:raise ValueError('配置已经变化，请重新读取')
            url=_url(body['base_url'],api=True)
            if actor is not None:check_target(url,old['base_url'],self.env)
            key=paired_key(url,old['base_url'],body['app_key'],old['app_key'])
            if not key:raise ValueError('请填写该流程的应用Key')
            # 仅写所编辑的阶段；另一阶段可能仍在继承环境配置。
            values[stage]={'base_url':url,'app_key':key,'revision':secrets.token_hex(16)}
            atomic_write(self.path,(json.dumps(values,ensure_ascii=False)+'\n').encode(),sync_parent=True)
            if actor is not None:
                logging.getLogger(__name__).info('Dify settings saved actor=%r stage=%s target=%r revision=%s',actor,stage,url,values[stage]['revision'])
        return self.status(stage)


class ConfiguredChatflows:
    def __init__(self,settings):
        self.settings=settings;self._lock=threading.RLock();self._clients={}
    @property
    def configured(self):
        try:return all(v['app_key'] and target_permitted(v['base_url'],self.settings.env) for v in self.settings.load().values())
        except Exception:return False
    def client(self,stage):
        value=self.settings.load()[stage]
        key=(stage,value['base_url'],value['app_key'])
        with self._lock:
            if not value['app_key'] or not target_permitted(value['base_url'],self.settings.env):raise FlowUnavailable('DIFY_NOT_CONFIGURED')
            if key not in self._clients:
                self._clients={k:v for k,v in self._clients.items() if k[0]!=stage}
                self._clients[key]=ChatflowClient(value['base_url'],value['app_key'],stage=stage,
                    timeout=float(self.settings.env.get('XUNJIA_DIFY_TIMEOUT_SECONDS','90')))
            return self._clients[key]
    def analyze(self,snapshot):return self.client('analysis').call(snapshot)
    def decide(self,context):return self.client('reply').call(context)


def dify_settings_router(settings,on_saved=lambda:None):
    router=APIRouter(prefix='/api/dify')
    @router.get('/{stage}/config')
    def status(request:Request,stage:str):
        user=getattr(request.state,'user',None)
        return {'ok':True,'data':{**settings.status(stage),'can_manage':can_manage(getattr(user,'user_id',None),settings.env)}}
    @router.put('/{stage}/config')
    def save(request:Request,stage:str,body:dict=Body(default_factory=dict)):
        user=getattr(request.state,'user',None)
        if user is None:raise HTTPException(401,'请先登录')
        actor=user.user_id
        if not can_manage(actor,settings.env):raise HTTPException(403,'仅配置维护者可以保存工作流')
        try:value=settings.save(stage,body,actor=actor)
        except PermissionError as exc:raise HTTPException(403,str(exc)) from None
        value['can_manage']=True
        on_saved()
        return {'ok':True,'data':value}
    @router.get('/{stage}/dsl')
    def dsl(request:Request,stage:str):
        settings.status(stage)
        path=Path(__file__).resolve().parents[1]/'dify/site_workflows'/('analysis.yml' if stage=='analysis' else 'reply.yml')
        if not path.is_file() or path.is_symlink():raise HTTPException(404,'流程DSL尚未随版本安装')
        return FileResponse(path,media_type='application/yaml',filename='xunjia-'+stage+'-0.6.0.yml')
    return router
