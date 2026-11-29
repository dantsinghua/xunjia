import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from deploy.common import validate_config
from server.dify_settings import DifySettings, dify_settings_router
from server.qa_workflow import QAWorkflow, WorkflowError


def stage_body(url='https://model.example/tenant', key='', revision=''):
    return {'base_url': url, 'app_key': key, 'expected_revision': revision}


def test_stage_policy_inheritance_and_scope(tmp_path):
    path = tmp_path / 'dify-workflows.json'
    env = {'XUNJIA_DIFY_MAINTAINERS': 'operator', 'XUNJIA_DIFY_URL': 'https://model.example/tenant/v1',
           'XUNJIA_DIFY_ANALYSIS_APP_KEY': 'a', 'XUNJIA_DIFY_REPLY_APP_KEY': 'r',
           'XUNJIA_DIFY_ALLOWED_BASES': 'https://model.example/tenant,https://model.example/new'}
    settings = DifySettings(path, env)
    app = FastAPI()

    @app.middleware('http')
    async def local_identity(request: Request, call_next):
        request.state.user = SimpleNamespace(user_id=request.headers.get('X-Test-Identity','reader'))
        return await call_next(request)

    app.include_router(dify_settings_router(settings))
    with TestClient(app) as client:
        route = '/api/dify/analysis/config'
        assert not client.get(route).json()['data']['can_manage']
        assert client.put(route,json=stage_body()).status_code == 403
        assert not path.exists()
        saved = client.put(route,json=stage_body(),headers={'X-Test-Identity':'operator'}).json()['data']
    assert saved['configured'] and saved['can_manage']
    revision = saved['revision']
    assert 'reply' not in json.loads(path.read_bytes())
    rotated = DifySettings(path, {**env, 'XUNJIA_DIFY_REPLY_APP_KEY':'new-reply'})
    assert rotated.load()['reply']['app_key'] == 'new-reply'
    before = path.read_bytes()
    for payload in (stage_body(revision='old'),stage_body('https://model.example/new',revision=revision),
                    stage_body('https://unapproved.example','new', revision)):
        with pytest.raises(ValueError):
            rotated.save('analysis',payload,actor='operator')
    assert path.read_bytes() == before
    rotated.save('analysis',stage_body('https://model.example/new','new',revision),actor='operator')
    assert rotated.load()['analysis']['app_key'] == 'new'


def test_managed_start_with_file_only(tmp_path):
    env = {'XUNJIA_DATABASE_URL':'oceanbase://x:y@localhost/xunjia_business','XUNJIA_RUN_BACKGROUND':'1',
           'XUNJIA_SSO_SECRET':'synthetic','XUNJIA_AUTH_SECRET':'s'*40,'XUNJIA_AGGREGATION_PROFILE':'/sample'}
    stage = {'base_url':'http://localhost/v1','app_key':'example','revision':'1'}
    p = tmp_path/'dify-workflows.json'
    p.write_text(json.dumps({'analysis':stage,'reply':stage})); p.chmod(0o600)
    assert validate_config(env,ready=True,config_dir=tmp_path) == []
    assert 'XUNJIA_DIFY_ANALYSIS_APP_KEY' in validate_config(env)


def test_qa_targets_revision_and_explicit_replacement(tmp_path,monkeypatch):
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS','ops')
    monkeypatch.setenv('XUNJIA_DIFY_ALLOWED_BASES','https://a.example,https://b.example')
    monkeypatch.setenv('XUNJIA_QA_ALLOWED_TOOL_BASES','https://callback.example/xj')
    qa = QAWorkflow(None,config_path=tmp_path/'qa.json')
    body = {'enabled':True,'base_url':'https://a.example','tool_base_url':'https://callback.example/xj','app_key':'a','expected_revision':''}
    with pytest.raises(PermissionError):qa.save(body,actor='reader')
    rev = qa.save(body,actor='ops')['revision']
    with pytest.raises(ValueError):qa.save({**body,'expected_revision':rev,'base_url':'https://b.example','app_key':''},actor='ops')
    with pytest.raises(ValueError):qa.save({**body,'expected_revision':rev,'tool_base_url':'https://callback.example/other'},actor='ops')
    assert qa.status()['revision']==rev
    assert qa.save({**body,'expected_revision':rev,'base_url':'https://b.example','app_key':'b'},actor='ops')['enabled']


def test_removed_destination_no_longer_serves_a_client(tmp_path,monkeypatch):
    from server.dify_settings import ConfiguredChatflows
    from server.negotiation.chatflow import FlowUnavailable
    env={'XUNJIA_DIFY_URL':'https://previous.example','XUNJIA_DIFY_ANALYSIS_APP_KEY':'sample','XUNJIA_DIFY_REPLY_APP_KEY':'reply'}
    settings=DifySettings(tmp_path/'ab.json',env)
    flows=ConfiguredChatflows(settings)
    assert flows.configured
    flows.client('analysis')
    settings.env['XUNJIA_DIFY_ALLOWED_BASES']='https://new.example'
    assert not flows.configured and not settings.status('analysis')['configured']
    with pytest.raises(FlowUnavailable):flows.client('analysis')
    qa=QAWorkflow(None,config_path=tmp_path/'qa.json')
    qa.save({'enabled':True,'base_url':'https://previous.example','tool_base_url':'https://callback.example','app_key':'sample','expected_revision':''})
    monkeypatch.setenv('XUNJIA_QA_ALLOWED_TOOL_BASES','https://new-callback.example')
    assert not qa.status()['configured']
    with pytest.raises(WorkflowError,match='QA_WORKFLOW_TARGET_UNAPPROVED'):qa.answer('reader','example')


def test_rollback_checks_actual_target_without_launching_service(tmp_path,monkeypatch):
    from pathlib import Path
    import sys
    import importlib.util
    root=Path(__file__).resolve().parents[2]
    monkeypatch.setattr(sys,'path',list(sys.path))
    monkeypatch.delitem(sys.modules,'common',raising=False)
    spec=importlib.util.spec_from_file_location('xunjia_rollback_probe',root/'deploy/manager.py')
    manager_module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager_module)
    Manager,DeployError=manager_module.Manager,manager_module.DeployError
    app = tmp_path/'releases'/'previous'/'app'
    (app/'deploy').mkdir(parents=True)
    manager = object.__new__(Manager)
    manager.prefix=tmp_path
    with pytest.raises(DeployError,match='ROLLBACK_RUNTIME_MISSING'):
        manager.precheck_rollback_runtime(app.parent,False)
    python = app.parent/'venv/bin/python'
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable))
    (app/'deploy/runtime.py').write_text("def prepare_launch(): raise ValueError(2)\n")
    with pytest.raises(DeployError,match='SUBPROCESS_FAILED'):
        manager.precheck_rollback_runtime(app.parent,True)
    (app/'deploy/runtime.py').write_text("def prepare_launch(): return None\nif __name__ == '__main__': raise AssertionError('started')\n")
    manager.precheck_rollback_runtime(app.parent,True)
