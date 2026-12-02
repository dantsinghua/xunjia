"""Explicit MySQL gate on an owned disposable container, never on 158 or a shared database."""
import json
import time
from tests.acceptance.remediation_mysql_20261102 import isolated_mysql
from server.negotiation.application_store import ApplicationStore, status_label
from server.negotiation.commands import Commands
from server.negotiation.service import Inquiry
from server.negotiation.runtime import Dispatcher


def item(code):
    return {'code':code,'name':'Synthetic','our_side':'BUY','peer_ids':['880000082'],
            'volume_wan':'1000','opening_yield_pct':'3.2','limit_yield_pct':'3.12','step_bp':'2','pricing_basis':'absolute'}

def test_mysql_new_inbound_after_unknown_claims_only_the_new_command_and_expired_initial_can_restart(isolated_mysql):
    connection,url=isolated_mysql
    with connection.cursor() as c:c.execute('CREATE DATABASE xunjia_business CHARACTER SET utf8mb4')
    now=[time.time()];repo=ApplicationStore(url,initialize=True,clock=lambda:now[0])
    try:
        owner,uid,wb='mysql-rfq-recovery','880000081','synthetic-mysql-workbench'
        repo.bind_account(owner,uid,wb)
        repo.save_preferences(owner,{'context_id':'synthetic-mysql-context','context_version':1,'context_ready':True,'context_epoch':0})
        service=Inquiry(repo);cmd=service.commands_core
        original=service.send_direct(owner,'first',[item('SYN-A')])['commands'][0]['command_id']
        claim=cmd.claim(owner,original);assert claim is not None
        wire=Dispatcher(service,None)._wire(owner,claim)
        cmd.receipt(owner,original,account_uid=uid,peer_uid='880000082',content_hash=wire['content_hash'],status='UNKNOWN',evidence='synthetic-unknown')
        saved=cmd.get(owner,original);mid=saved['member_id'];tid=saved['thread_id']
        now[0]+=1
        message=repo.ingest(owner,tid,event_id='synthetic-inbound',source_seq=1,text='SYN-A 请继续报价',trade_day=service.trade_day(),direction='in')
        analysis=repo.claim_analysis(owner,tid,force=True)
        repo.commit_analysis(owner,analysis['analysis_id'],analysis['lease_token'],scopes={message:[mid]},observations=[])
        with repo.write(owner) as tx:basis=cmd._basis(tx,owner,mid,False)
        result=cmd.propose(owner,mid,basis=basis,request_id='independent-reply',proposal={'kind':'CLARIFY','text':'synthetic follow-up'},validator=lambda value:value,expires_at=now[0]+120)
        assert result['state']=='QUEUED'
        assert cmd.claim(owner,result['command_id']) is not None
        assert cmd.execution_permission(owner,result['command_id'])
        assert cmd.get(owner,original)==saved and cmd.claim(owner,original) is None
        assert status_label(repo.group_rows(owner)[0],repo.group_rows(owner)[0]['peers'][0])=='询价中'
        queued=service.send_direct(owner,'expire-first',[item('SYN-B')])['commands'][0]['command_id']
        now[0]+=repo.settings.explicit_command_ttl_seconds+1
        Dispatcher(service,None).run_once()
        expired=cmd.get(owner,queued)
        assert expired['state']=='CANCELLED' and json.loads(expired['result_json'])['reason']=='EXPIRED_BEFORE_DISPATCH'
        restarted=service.send_direct(owner,'explicit-restart',[item('SYN-B')])['commands'][0]['command_id']
        assert restarted!=queued and cmd.get(owner,queued)==expired
    finally:repo.db.close()
