"""V2 production HTTP projections and explicit human actions.
Compatibility URLs map to new group/member state; no legacy-table queries.
"""
from __future__ import annotations
import asyncio
import base64
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from typing import Literal
import json
import tempfile
from contextlib import closing,nullcontext
from fastapi import APIRouter,Body,Query,Request,HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from .prices import InvalidFact,Price,number,comparison
from .store import encoded, native_sent_at
from ..channel_readiness import ChannelUnavailable
from .application_store import TRANSPORT_RETIRED, status_label as label
from .runtime import Inbox
from ..market import parse_filter
from ..quote_runtime import public_static
def router(service,market,tools,transport,*,collector_selection=None):
    r=APIRouter(prefix='/api');store=service.store;commands=service.commands_core
    def owner(req):return req.state.user.user_id
    def submission(req, operation):
        # The shared collector lock covers only reading the selected context.
        # Valuation, gateway and database work run outside it; the service
        # re-checks this binding fence inside its commit transaction.
        fence=None
        with collector_selection._lock if collector_selection else nullcontext():
            if collector_selection:
                binding=store.binding_for(owner(req))
                if binding is None:raise PermissionError('尚未绑定本人采集账号，请先在账号设置中完成绑定')
                context=binding.get('context_id')
                if context and req.headers.get('X-Xunjia-Context')!=context:
                    raise ChannelUnavailable('ACCOUNT_CONTEXT_CHANGED','当前账号或配置已变化，请重新读取并填写本次发送；未提交')
                if binding:fence={key:binding.get(key) for key in ('account_uid','workbench_id','version','context_id')}
        try:return {'ok':True,'data':operation(fence)}
        except (ValueError,PermissionError) as exc:
            if hasattr(exc,'submitted'):raise
            # These are pre-commit domain rejections; server/network faults
            # remain uncertain and must be queried with the same request id.
            raise ChannelUnavailable('SUBMISSION_REJECTED',str(exc)) from None

    def require_online(req):
        guard=getattr(collector_selection,"require_online",None)
        if callable(guard):guard(owner(req))
    def bound(req):
        binding=store.binding_for(owner(req))
        if not binding:raise PermissionError('尚未绑定本人采集账号')
        return binding
    def thread_for(who,peer):
        selected=store.binding_for(who)
        with store.db.transaction(write=False) as tx:
            row=tx.execute('SELECT thread_id FROM xj2_thread WHERE owner_id=? AND peer_uid=? AND account_uid=? AND workbench_id=? ORDER BY thread_id',(who,peer,selected['account_uid'] if selected else '',selected['workbench_id'] if selected else '')).fetchall()
        if len(row)!=1:raise InvalidFact('请明确选择唯一对手聊天线程')
        return row[0]['thread_id']
    def adapter(b,route=None):
        route=route or b['transport'];adapters=getattr(transport,'adapters',{})
        if route!='oss':raise InvalidFact(TRANSPORT_RETIRED)
        a=adapters.get((b['owner_user_id'],b['account_uid'],route))
        if a is None:raise InvalidFact('传输适配器尚未配置')
        return a
    @r.get('/negotiation/capacity')
    def capacity(request:Request):
        b=bound(request)
        return {'ok':True,'data':store.counterparty_capacity(owner(request),b['account_uid'])}
    @r.get('/negotiation/state')
    def state(request:Request):return {'ok':True,'data':store.snapshot(owner(request))}
    @r.get('/negotiation/messages/{thread_id}')
    def messages(request:Request,thread_id:str,after_revision:int=Query(0,ge=0),limit:int=Query(200,ge=1,le=500)):
        return {'ok':True,'data':store.raw_page(owner(request),thread_id,after_revision=after_revision,limit=limit)}
    @r.get('/negotiation/messages/{message_id}/trace')
    def message_trace(request:Request,message_id:str):
        # Historical ownership comes from the persisted thread, not the
        # currently selected collector. This read must work while it is offline.
        try:return {'ok':True,'data':store.message_trace(owner(request),message_id)}
        except LookupError as exc:raise HTTPException(status_code=404,detail=str(exc)) from None
    @r.get('/negotiation/updates')
    async def updates(request:Request,after:int=Query(0,ge=0)):
        who=owner(request)
        supplied=request.headers.get('Authorization','')
        token=supplied[7:] if supplied.startswith('Bearer ') else request.headers.get('X-Auth-Token','')
        def authorized():
            auth=getattr(request.app.state,'auth',None)
            verify=getattr(auth,'verify_token',None)
            if not callable(verify):return False
            try:user=verify(token)
            except Exception:return False
            return user is not None and getattr(user,'user_id',None)==who
        async def events():
            revision=after
            while not await request.is_disconnected():
                if not authorized():return
                current=await asyncio.to_thread(store.projection_version,who)
                if not authorized():return
                if current>revision:
                    revision=current;yield 'id: '+str(revision)+'\nevent: changed\ndata: '+encoded({'revision':revision})+'\n\n'
                else:yield ': keepalive\n\n'
                await asyncio.sleep(1)
        return StreamingResponse(events(),media_type='text/event-stream',headers={'X-Accel-Buffering':'no'})
    @r.post('/negotiation/messages/{message_id}/association')
    def correct_association(request:Request,message_id:str,body:dict=Body(default_factory=dict)):
        return {'ok':True,'data':store.correct_association(owner(request),body.get('thread_id'),message_id,
            body.get('member_ids'),body.get('expected_revision'),body.get('reason'))}
    @r.get('/negotiation/quarantine')
    def quarantine(request:Request,state:Literal['QUARANTINED','WAITING_TARGET','REPLAYED','DISCARDED']|None=None,
                   limit:int=Query(100,ge=1,le=500),after:str|None=Query(None,max_length=64)):
        who=owner(request)
        binding=store.binding_for(who)
        items=store.quarantined(who,state=state,limit=limit+1,after=after)
        return {'ok':True,'data':[store.public_quarantine(who,binding,item) for item in items[:limit]],
                'next':items[limit-1]['quarantine_id'] if len(items)>limit else None}
    @r.post('/negotiation/quarantine/{quarantine_id}/replay')
    def replay_quarantine(request:Request,quarantine_id:str):
        return {'ok':True,'data':Inbox(service,transport).replay(owner(request),quarantine_id)}
    @r.post('/negotiation/quarantine/{quarantine_id}/discard')
    def discard_quarantine(request:Request,quarantine_id:str):
        if not store.resolve_quarantine(owner(request),quarantine_id,'DISCARDED'):raise InvalidFact('QUARANTINE_NOT_REPLAYABLE')
        return {'ok':True,'data':{'quarantine_id':quarantine_id,'state':'DISCARDED'}}
    @r.post('/negotiation/threads/{thread_id}/analysis/skip')
    def skip_analysis(request:Request,thread_id:str,body:dict=Body(default_factory=dict)):
        # Only the owner's own current thread; the store re-checks the dead-letter range.
        return {'ok':True,'data':store.skip_failed_analysis(owner(request),thread_id,analysis_id=body.get('analysis_id'),
            through_revision=body.get('through_revision'),reason=body.get('reason'))}
    def set_sending(request, allowed, **scope):
        store.set_sending(owner(request), allowed, **scope)
        return {'ok': True, 'data': {**scope, 'analysis_enabled': True}}
    @r.post('/negotiation/groups/{group_id}/sending')
    def group_sending(request:Request,group_id:str,body:dict=Body(default_factory=dict)):
        if body.get("allowed") is True:require_online(request)
        return set_sending(request, body.get('allowed'), group_id=group_id)
    @r.post('/negotiation/members/{member_id}/sending')
    def member_sending(request:Request,member_id:str,body:dict=Body(default_factory=dict)):
        if body.get("allowed") is True:require_online(request)
        return set_sending(request, body.get('allowed'), member_id=member_id)
    @r.get('/negotiation/members/{member_id}/context')
    def context(request:Request,member_id:str):return {'ok':True,'data':store.context(owner(request),member_id)}
    @r.get('/negotiation/members/{member_id}/decisions')
    def decisions(request:Request,member_id:str):
        with store.db.transaction(write=False) as tx:
            member=store._member(tx,owner(request),member_id)
            store.require_current_thread(tx,owner(request),member['thread_id'])
            rows=tx.execute('SELECT * FROM xj2_decision WHERE member_id=? ORDER BY created_at DESC LIMIT 100',(member_id,)).fetchall()
        return {'ok':True,'data':[{**dict(row),'result':json.loads(row['result_json'])} for row in rows]}
    @r.post('/im/binding')
    def bind(request:Request,body:dict=Body(default_factory=dict)):
        if collector_selection and collector_selection.configured:
            raise InvalidFact('请从采集端目录选择工作台和企点号，使用版本校验的选择接口')
        return {'ok':True,'data':store.bind_account(owner(request),body.get('account_uid'),body.get('workbench_id'),body.get('transport','oss'))}
    @r.post('/im/binding/select')
    def select_collector(request:Request,body:dict=Body(default_factory=dict)):
        if not collector_selection or not collector_selection.configured:raise InvalidFact('当前服务尚未接入采集端目录发现')
        return {'ok':True,'data':collector_selection.select(owner(request),body)}
    @r.post('/im/catalog/refresh')
    def refresh_collectors(request:Request):
        if not collector_selection or not collector_selection.configured:raise InvalidFact('当前服务尚未接入采集端目录发现')
        return {'ok':True,'data':collector_selection.catalog(owner(request),refresh=True)}
    @r.post('/im/session-reset')
    def request_reset(request:Request,body:dict=Body(default_factory=dict)):
        require_online(request)
        return {'ok':True,'data':service.session_reset.request(owner(request),body)}
    @r.get('/im/session-reset')
    def latest_reset(request:Request):
        return {'ok':True,'data':service.session_reset.get(owner(request))}
    @r.get('/im/session-reset/{reset_id}')
    def reset_status(request:Request,reset_id:str):
        return {'ok':True,'data':service.session_reset.get(owner(request),reset_id)}
    @r.post('/im/rfq/preview')
    def preview(request:Request,body:dict=Body(default_factory=dict)):
        require_online(request)
        return {'ok':True,'data':service.preview(owner(request),body.get('request_id'),body.get('items'))}
    @r.post('/im/rfq/send-direct')
    def send_direct(request:Request,body:dict=Body(default_factory=dict)):
        if set(body)-{'request_id','items'}:
            raise InvalidFact('直接发送只接受本次询价参数及请求编号')
        return submission(request,lambda fence:service.send_direct(owner(request),body.get('request_id'),body.get('items'),binding_fence=fence))
    @r.post('/im/rfq/send')
    def confirm(request:Request,body:dict=Body(default_factory=dict)):
        if 'items' in body:raise InvalidFact('须先预览并确认，不能直接发送原始明细')
        return submission(request,lambda fence:service.confirm(owner(request),body.get('batch_id'),body.get('expected_version'),body.get('request_id'),binding_fence=fence))
    @r.get('/im/rfq/status')
    def rfq_status(request:Request):
        who=owner(request)
        if store.binding_for(who) is None:
            return {'ok':True,'data':{'engine':'v22','items':[],'sessions':[],'bound':False}}
        groups=store.group_rows(who);items=[];sessions=[]
        for g in groups:
            if g['archived']:continue
            items.append({'code':g['bond_code'],'group_id':g['group_id'],'status':label(g),'summary':g['summary']})
            sessions.extend({'session_id':p['member_id'],'code':g['bond_code'],'status':label(g,p),'revision':p['version'],'command_id':p['pending_command_id'],'command_status':str(p['command_state'] or '').lower()} for p in g['peers'])
        return {'ok':True,'data':{'engine':'v22','items':items,'sessions':sessions,'bound':True}}
    @r.post('/bot/toggle')
    def bot(request:Request,body:dict=Body(default_factory=dict)):
        if body.get("status")=="正常":
            require_online(request)
            guard=getattr(service,'submit_guard',None)
            if guard is not None:guard(owner(request))
        if body.get('status') not in ('正常','停止'):raise InvalidFact('指定正常或停止')
        return {'ok':True,'data':service.set_bot(owner(request),body['status']=='正常')}
    @r.get('/monitor/summary')
    def summary(request:Request):
        bound(request);s=store.snapshot(owner(request))
        guard=getattr(service,'submit_guard',None)
        channel=guard.report(owner(request)) if callable(getattr(guard,'report',None)) else {'ready':True}
        status='停止' if not s['send_allowed'] else '正常' if channel['ready'] else '通道不可用'
        return {'ok':True,'data':{'revision':s['revision'],'engine':'v22','bot':{'status':status,'enabled':bool(s['send_allowed'])},'sending':channel,'stats':[
            {'label':'券组','value':len(s['groups']),'unit':'组','sub':'按券共享目标量'},
            {'label':'对手子会话','value':sum(len(g['peers']) for g in s['groups']),'unit':'个','sub':'逐对手独立价量'},
            {'label':'待解析线程','value':sum(t['analysis_pending'] for t in s['threads']),'unit':'个','sub':'停止发送仍继续分析'}]}}
    @r.get('/monitor/counterparties')
    def counterparties(request:Request):
        bound(request);s=store.snapshot(owner(request));peers={}
        for g in s['groups']:
            if g['archived']:continue
            for p in g['peers']:
                cp=peers.setdefault(p['thread_id'],{'cp_id':p['peer_uid'],'name':p['peer_uid'],'thread_id':p['thread_id'],'channel':'qidian','bonds':[]})
                side='ofr' if g['our_side']=='BUY' else 'bid';q=p['quotes'][side];price=q.get('price')
                compared=comparison(Price.load(price),g['boundary'],our_side=g['our_side']) if price and g['boundary'] else None
                stage = label(g, p)
                cp['bonds'].append({'session_id':p['member_id'],'group_id':g['group_id'],'code':g['bond_code'],'name':g['plan'].get('name',g['bond_code']),
                    'state':g['state'],'stage':stage,'quote':stage,'phase':stage,'own_side':g['our_side'],
                    'own_limit':g['boundary']['value'] if g['boundary'] else None,'peer_quote':price.get('value') if price else None,
                    'gap_bp':compared['raw_gap'] if compared and compared['unit']=='BP' else None,'quotes':p['quotes'],
                    'peer_volume_wan':q['volume_wan'],'analysis_pending':p['analysis_pending'],'summary':g['summary'],
                    'freshness':q['validity'],'finality':q['finality'],'revision':p['version'],
                    'group_revision':g['version'],'group_send_allowed':bool(g['send_allowed']),
                    'member_send_allowed':bool(p['send_allowed']),
                    'send_allowed':bool(s['send_allowed'] and g['send_allowed'] and p['send_allowed']),
                    'pending_command_id':p['pending_command_id'],'command_state':p['command_state'],
                    'response_state':p['response_state'],'trade_day':g['trade_day'],
                    'needs_review':bool(g['review_needed'])})
        for thread in s['threads']:
            peers.setdefault(thread['thread_id'],{'cp_id':thread['peer_uid'],'name':thread['peer_uid'],'thread_id':thread['thread_id'],'channel':'qidian','bonds':[]})
        return {'ok':True,'revision':s['revision'],'data':list(peers.values())}
    @r.get('/monitor/chat')
    def chat(request:Request,cp:str='',cursor:str='',limit:int=Query(50,ge=1,le=200)):
        bound(request)
        try:tid=thread_for(owner(request),cp)
        except InvalidFact:return {'ok':True,'data':{'cp':{'cp_id':cp,'name':cp},'messages':[],'hasMore':False,'nextCursor':None}}
        before=None
        if cursor:
            try:before=int(base64.urlsafe_b64decode(cursor+'='*(-len(cursor)%4)).decode())
            except Exception:raise InvalidFact('聊天游标无效') from None
        # 空页也返回当前修订号。选定游标后再读取正文，保留前后两次账号归属校验。
        data=store.raw_page(owner(request),tid,limit=0)
        # Pagination is stable on receive sequence; UI ordering stays by native time.
        with store.db.transaction(write=False) as tx:
            query='SELECT ingest_revision FROM xj2_message WHERE thread_id=?';args=[tid]
            cutoff=store.workspace_cut(tx,owner(request),tid)
            if cutoff>=0:query+=' AND ingest_revision>? AND historical=0';args.append(cutoff)
            if before is not None:query+=' AND ingest_revision<?';args.append(before)
            positions=tx.execute(query+' ORDER BY ingest_revision DESC LIMIT ?',(*args,limit+1)).fetchall()
        positions=[p['ingest_revision'] for p in positions];selected=positions[:limit]
        if selected:data=store.raw_page(owner(request),tid,after_revision=min(selected)-1,limit=limit)
        messages=[]
        for m in data['messages'] if selected else []:
            if m['ingest_revision'] not in selected:continue
            contexts=[{'code':c['bond_code'],'name':c['name'],'member_id':c['member_id'],'relation':c['relation']} for c in m['contexts']]
            messages.append({'id':m['message_id'],'text':m['text'],'dir':m['direction'],'role':'self' if m['direction']=='out' else 'peer',
                'time':m['occurred_at'],'received_at':m['received_at'],'revision':m['ingest_revision'],
                'projection_revision':data['revision'],'analysis_state':m['analysis_state'],
                'received':True,'landed':True,'contexts':contexts,'bond':contexts[0]['code'] if len(contexts)==1 else '',
                'bond_state':'解析中' if m['analysis_state']=='QUEUED' else '待核验' if m['analysis_state']=='NEEDS_REVIEW' else '解析失败待人工' if m['analysis_state']=='FAILED_REVIEW' else '已分析','tag':m['analysis_state'],'kind':m['kind'],'target_id':m['target_id']})
        messages.sort(key=lambda m:(m['time'],m['revision']))
        return {'ok':True,'data':{'revision':data['revision'],'cp':{'cp_id':cp,'name':cp},'messages':messages,
          'hasMore':len(positions)>limit,'nextCursor':base64.urlsafe_b64encode(str(min(selected)).encode()).decode().rstrip('=') if len(positions)>limit else None}}
    @r.get('/monitor/detail')
    def detail(request:Request,cp:str=''):
        rows=service.sessions(owner(request));rows=[s for s in rows if not cp or s['peer_id']==cp]
        return {'ok':True,'data':[{'id':s['session_id'],'group_id':s['group_id'],'name':s['policy'].get('name',s['bond_code']),'code':s['bond_code'],
            'state':s['state'],'policy':s['policy'],'quotes':s['quotes'],'peer_quote':s['peer_quote'],'our_quote':s['our_quote'],
            'dir':s['policy'].get('our_side'),'my_floor':s['policy'].get('limit_yield_pct'),'my_vol_wan':s['policy'].get('volume_wan'),
            'theirVol':s['peer_quote']['volume_wan'],'peer_final_yield':s['peer_quote'].get('yield_pct'),'summary':s['summary'],
            'analysis_pending':s['analysis_pending'],'trader':request.state.user.display_name} for s in rows]}
    @r.post('/monitor/send')
    def send(request:Request,body:dict=Body(default_factory=dict)):
        return submission(request,lambda fence:service.manual_send(owner(request),body.get('cp'),body.get('text'),body.get('request_id'),binding_fence=fence))
    @r.post('/im/send')
    def im_send(request:Request,body:dict=Body(default_factory=dict)):
        return submission(request,lambda fence:service.manual_send(owner(request),body.get('uin'),body.get('text'),body.get('request_id'),binding_fence=fence))
    @r.post('/session/{session_id}/takeover')
    def takeover(request:Request,session_id:str):
        return set_sending(request, False, member_id=session_id)
    @r.post('/im/inquiry/session/pause')
    def pause(request:Request,body:dict=Body(default_factory=dict)):
        mid=body.get('member_id') or body.get('session_id')
        if not mid:raise InvalidFact('请选择单券对手子会话，不能隐式暂停整个线程')
        return set_sending(request, False, member_id=mid)
    @r.post('/im/inquiry/session/resume')
    def resume(request:Request,body:dict=Body(default_factory=dict)):
        require_online(request)
        mid=body.get('member_id') or body.get('session_id')
        if not mid:raise InvalidFact('请选择需要恢复的单券对手子会话')
        return set_sending(request, True, member_id=mid)
    @r.post('/im/inquiry/status')
    def stop_bond(request:Request,body:dict=Body(default_factory=dict)):
        if body.get('status') not in ('已撤价','已放弃'):raise InvalidFact('不能通过按钮伪造成交或对方报价')
        return {'ok':True,'data':service.stop_sessions(owner(request),[body.get('code')])}
    @r.post('/sessions/{member_id}/archive')
    def archive(request:Request,member_id:str):
        with store.write(owner(request)) as tx:
            member=store._member(tx,owner(request),member_id);g=store._group(tx,owner(request),member['group_id'])
            for participant in tx.execute('SELECT thread_id FROM xj2_peer WHERE group_id=?',(g['group_id'],)).fetchall():
                store.require_current_thread(tx,owner(request),participant['thread_id'])
            active=tx.execute("SELECT c.command_id FROM xj2_command c LEFT JOIN xj2_command_member cm ON cm.command_id=c.command_id LEFT JOIN xj2_peer participant ON participant.member_id=cm.member_id WHERE (c.group_id=? OR participant.group_id=?) AND c.state IN ('QUEUED','PENDING','UNKNOWN') LIMIT 1",(g['group_id'],g['group_id'])).fetchone()
            if active or g['send_allowed']:raise InvalidFact('先停止券组并完成所有命令对账')
            tx.execute('UPDATE xj2_group SET archived=1,version=version+1 WHERE group_id=?',(g['group_id'],))
        return {'ok':True,'data':{'archived_group':g['group_id']}}
    @r.get('/im/receipts/{command_id}')
    def receipt(request:Request,command_id:str):
        row=commands.review(owner(request),command_id);result=json.loads(row['result_json'])
        reason=result.get('reason','')
        if not reason and row['state'] in ('FAILED','UNKNOWN'):
            reason=next((r.get('evidence','') for r in reversed(result.get('receipts',[]))
                         if r.get('status')==row['state']), '')
        proof = native_sent_at(row)
        decision = result.get('adjudication', {})
        selected = decision.get('native_id') if decision.get('active') else row['native_id']
        if row['state']=='SENT' and proof is None:
            reason = '发送结果已记录，但缺少与当前原生消息一致的可信时间；跨日确认需明确恢复发送后重新询问'
        return {'ok':True,'data':{'cmd_id':command_id,'status':row['state'].lower(),'ok':row['state']=='SENT','reason':reason,'expected_result_hash':row['expected_result_hash'],'native_id':selected,
            'verified_sent':proof is not None,'sent_at':proof,
            'review_context':row['review_context'],'result':result,'reconcile_status':row['reconcile_status']}}
    @r.get('/im/commands/unknown')
    def unknown(request:Request):
        return {'ok':True,'data':[{'cmd_id':c['command_id'],'peer_id':c['review_context']['peer_id'],
            'account_uid':c['review_context']['account_uid'],'workbench_id':c['review_context']['workbench_id'],
            'retired':c['review_context']['retired'],'status':c['state'].lower(),
            'text':json.loads(c['body_json']).get('text',''),'created_at':c['created_at'],
            'expected_result_hash':c['expected_result_hash'],'review_context':c['review_context'],
            'reconcile_status':c['reconcile_status'],
            'conflict':json.loads(c['result_json']).get('conflict',False)}
            for c in commands.unresolved(owner(request)) if c['state']=='UNKNOWN' or c['review_context']['retired']]}
    @r.post('/im/receipts/{command_id}/reconcile')
    def reconcile(request:Request,command_id:str,body:dict=Body(default_factory=dict)):
        status=str(body.get('status','')).upper()
        if status=='SENT' and not body.get('native_id'):raise InvalidFact('确认已发送必须提供原生消息ID，不可只凭文字推断')
        value=commands.adjudicate(owner(request),command_id,confirmed=body.get('confirmed'),expected_result_hash=body.get('expected_result_hash'),status=status,evidence=body.get('evidence'),native_id=body.get('native_id'))
        return {'ok':True,'data':{'state':value,'needs_review':value=='UNKNOWN'}}
    def links_view(request):
        if (collector_selection and collector_selection.configured
                and store.binding_for(owner(request)) is None):
            return {'links':[],'hints':{'selection':'请先配置文件中转，再选择采集端工作台与台内企点号'}}
        b=bound(request);links=[]
        checks=store.preferences(owner(request)).get('collector_directory_checks',{}) if collector_selection and collector_selection.configured else {}
        for route in ('oss',):
            try:adapter(b,route);configured=True
            except InvalidFact:configured=False
            check=checks.get(route,{})
            tested=bool(configured and all(check.get(k)==b[k] for k in ('account_uid','workbench_id','version')))
            stale=True
            if tested:
                if route=='oss' and collector_selection and collector_selection.configured:
                    try:
                        fresh=collector_selection.freshness(owner(request))
                        if any(fresh.get(k)!=check.get(k) for k in ('publication_id','publication_hash')):check=fresh
                    except PermissionError:raise
                    except (ValueError,OSError):check={**check,'stale':True}
                try:stale=bool(check.get('stale')) or not 0<=store.clock()-float(check['updated_at'])<=300
                except (KeyError,TypeError,ValueError):pass
            links.append({'id':b['account_uid']+':'+route,'account_id':b['account_uid'],'account_uid':b['account_uid'],'self_uid':b['account_uid'],
              'mode':route,'name':request.state.user.display_name,'workbench_id':b['workbench_id'],'active':route==b['transport'],
              'configured':configured,'version':b['version'],'context_id':store.preferences(owner(request)).get('context_id',''),'tested':tested,'catalog_stale':stale,
              'state':('缓存目录已校验' if stale else '目录已校验') if tested else '未检查' if configured else '未配置',
              'account':{'id':b['account_uid'],'self_uid':b['account_uid'],'label':b['account_uid'],'state':'已绑定'},
              'form':{route:{'workbench_id':b['workbench_id'],'account_uid':b['account_uid']}},'contacts':[],'secret_set':configured})
        retired={'code':'TRANSPORT_RETIRED','hint':TRANSPORT_RETIRED.partition(':')[2]} if b['transport']!='oss' else {}
        return {'active_id':b['account_uid']+':'+b['transport'],'links':links,'binding_version':b['version'],**retired}
    @r.get('/im/links')
    def links(request:Request):return {'ok':True,'data':links_view(request)}
    @r.get('/im/contacts')
    def contacts(request:Request,refresh:int=Query(0,ge=0,le=1)):
        if collector_selection and collector_selection.configured:
            return {'ok':True,'data':collector_selection.contacts(owner(request),refresh=bool(refresh))}
        b=bound(request);data=adapter(b).contacts()
        if data.get('account_uid')!=b['account_uid']:raise InvalidFact('通讯录账号不匹配')
        people=[{k:str(row.get(k) or '') for k in ('uin','name','remark')} for row in data.get('contacts',[]) if isinstance(row,dict)]
        return {'ok':True,'data':{'source':b['transport'],'contacts':people,'org':data.get('org',{}),'name':request.state.user.display_name,'account_id':b['account_uid']}}
    @r.get('/im/files')
    def files(request:Request,before:int|None=Query(None,ge=1),limit:int=Query(50,ge=1,le=100)):
        if set(request.query_params)-{'before','limit'}:raise InvalidFact('文件记录只读取本人已选采集端与账号')
        if not collector_selection or not collector_selection.configured:raise InvalidFact('当前服务尚未接入文件中转目录')
        return {'ok':True,'data':collector_selection.files(owner(request),before=before,limit=limit)}
    @r.get('/im/catalog')
    def catalog(request:Request):
        if collector_selection and collector_selection.configured:
            return {'ok':True,'data':collector_selection.catalog(owner(request))}
        b=bound(request);data=adapter(b).catalog()
        if data.get('account_uid')!=b['account_uid'] or data.get('workbench_id')!=b['workbench_id']:raise InvalidFact('采集目录身份不一致')
        return {'ok':True,'data':{'workbenches':[{'workbench_id':b['workbench_id'],'stale':False,'accounts':[{'account_uid':b['account_uid'],'account_nick':request.state.user.display_name}],'capabilities':data.get('capabilities',[])}]}}
    @r.post('/im/links/{link_id}/activate')
    def activate(request:Request,link_id:str,body:dict=Body(default_factory=dict)):
        b=bound(request);account,_,route=link_id.rpartition(':')
        if account!=b['account_uid']:raise PermissionError('通道不属于本人')
        adapter(b,route);store.switch_transport(owner(request),route,body.get('expected_version'))
        return {'ok':True,'data':links_view(request)}
    @r.post('/im/links/{link_id}/test')
    def test_link(request:Request,link_id:str):
        b=bound(request);account,_,route=link_id.rpartition(':')
        if account!=b['account_uid']:raise PermissionError('通道不属于本人')
        if collector_selection and collector_selection.configured and route=='oss':
            book=collector_selection.check(owner(request))
            return {'ok':True,'data':{'passed':True,'steps':[{'name':'所选账号目录校验','ok':True,
                'detail':'已校验认证缓存，目录已过期，尚未确认实时连接' if book.get('stale') else '已校验所选账号目录；不代表原生发送成功'}],
                'link':next(x for x in links_view(request)['links'] if x['mode']==route)}}
        a=adapter(b,route);data=a.catalog();book=a.contacts()
        valid=data.get('account_uid')==book.get('account_uid')==b['account_uid']
        return {'ok':True,'data':{'passed':valid,'steps':[{'name':'目录只读检查','ok':valid,'detail':'不代表原生发送成功'}],'link':next(x for x in links_view(request)['links'] if x['mode']==route)}}
    @r.get('/bonds')
    def bonds(request:Request,filter:str='',groups:str='',channel:str='best',broker:str='',before:int=0,beforeUni:str='',limit:int=Query(50,ge=1,le=500)):
        spec=parse_filter(filter) if filter else parse_filter({'groups':[x for x in groups.split(',') if x] or ['bond-all'],'channel':channel,'broker':broker})
        return market.page(owner(request),filter_spec=spec,before=before,before_uni=beforeUni,limit=limit)
    @r.post('/bonds/resolve')
    def resolve(request:Request,body:dict=Body(default_factory=dict)):
        return streamed_json(market.resolve_page(owner(request),body.get('selection',body)),'data')
    @r.get('/brokers')
    def brokers():return {'ok':True,'data':market.brokers_provider() if market.brokers_provider else []}
    @r.get('/bond-static/all')
    def all_static():return {'ok':True,'data':[public_static(v) for v in market.static_provider()] if market.static_provider else []}
    @r.get('/bond-static')
    def selected_static(codes:str=''):
        wanted=set(codes.split(','));rows=market.static_provider() if market.static_provider else []
        return {'ok':True,'data':[public_static(v) for v in rows if str(v.get('bond_uni_code')) in wanted]}
    @r.get('/bond/{code}')
    def bond(request:Request,code:str):
        detail=market.detail(owner(request),code)
        if detail is None:return {'ok':False,'hint':'债券数据源尚无对应记录'}
        return {'ok':True,'data':detail}
    @r.post('/tools/{name}')
    @r.post('/agent/tools/{name}')
    def tool(name:str,body:dict=Body(default_factory=dict)):
        from .chatflow import json_object
        args=json_object(body['arguments_json']) if 'arguments_json' in body else body
        return tools.invoke(name,args)
    @r.get('/im/inquiry/floor')
    def floors(request:Request):
        who=owner(request);has_binding=store.binding_for(who) is not None
        values=store.preferences(who).get('floors',{}) if has_binding else {}
        return {'ok':True,'data':{'items':[{'code':k,**v} for k,v in values.items()],'bound':has_binding}}
    def save_floor(request,codes,kind,value):
        who=owner(request)
        if kind not in ('bp','yield'):raise InvalidFact('未知底价口径')
        n=number(str(value));codes=list(dict.fromkeys(codes))
        if not 1<=len(codes)<=500:raise InvalidFact('请选择1到500只明确债券')
        with store.write(who) as tx:
            b=store.require_binding(tx,who);prefs=json.loads(b['config_json'])
            # 同一个 owner 的换绑与底价写入串行；等待选券期间过时的请求必须由原账号重新确认。
            if (request.headers.get('X-Xunjia-Context') or '') != (prefs.get('context_id') or ''):
                raise HTTPException(409,'底价保存前绑定账号已变化，请刷新后重新选择')
            values=prefs.setdefault('floors',{})
            for code in codes:
                values[code]={'kind':kind,'value':str(n),'revision':values.get(code,{}).get('revision',0)+1}
            tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(encoded(prefs),who))
        # Saved defaults do not silently change already-authorized active groups.
        return {'ok':True,'data':{'applied':codes,'count':len(codes),'kind':kind,'value':str(n),'active_groups_unchanged':True}}
    @r.post('/im/inquiry/floor')
    def floor(request:Request,body:dict=Body(default_factory=dict)):
        kind=body.get('kind','bp');return save_floor(request,body.get('codes',[]),kind,body.get('bp') if kind=='bp' else body.get('value'))
    @r.post('/instruction/floor')
    def instruction(request:Request,body:dict=Body(default_factory=dict)):
        return save_floor(request,list(dict.fromkeys(v['code'] for v in market.resolve(owner(request),body))),'bp',body.get('bp'))
    def strategy_view(prefs):
        value=prefs.get('strategy')
        return {'templates':[value] if value else [],'active_template_id':value.get('template_id') if value else None,'system':value.get('system',{}) if value else {},'configured':bool(value)}
    @r.get('/strategy')
    def strategy(request:Request):
        who=owner(request);has_binding=store.binding_for(who) is not None
        prefs=store.preferences(who) if has_binding else {}
        return {'ok':True,'data':{**strategy_view(prefs),'bound':has_binding}}
    def strategy_value(body):
        """Persist only the known template fields; unknown request keys are not stored."""
        template=body.get('template_id')
        if not isinstance(template,str) or not 1<=len(template.strip())<=64:raise InvalidFact('策略必须有1到64字的名称')
        value={'template_id':template}
        if number(str(body.get('step_bp','')),'步幅')<=0:raise InvalidFact('策略步幅必须为正数')
        value['step_bp']=body['step_bp']
        for key in ('start_offset_bp','boundary_bp'):
            if body.get(key) is not None:number(str(body[key]),key);value[key]=body[key]
        if 'strict_match' in body:
            if type(body['strict_match']) is not bool:raise InvalidFact('strict_match须为布尔值')
            value['strict_match']=body['strict_match']
        system=body.get('system',{})
        if not isinstance(system,dict) or set(system)-{'s1_round_lot_wan','s2_crossday_bp'}:raise InvalidFact('策略系统参数无效')
        for item in system.values():
            if item is not None:number(str(item),'策略系统参数')
        if system:value['system']=system
        if len(encoded(value))>4096:raise InvalidFact('策略内容过大')
        return value
    @r.post('/strategy')
    def set_strategy(request:Request,body:dict=Body(default_factory=dict)):
        prefs=store.save_preferences(owner(request),{'strategy':strategy_value(body)})
        return {'ok':True,'data':strategy_view(prefs)}
    @r.post('/rfq/stop')
    def rfq_stop(request:Request,body:dict=Body(default_factory=dict)):
        return {'ok':True,'data':service.stop_sessions(owner(request),list(dict.fromkeys(v['code'] for v in market.resolve(owner(request),body))))}
    @r.post('/rfq/start')
    def rfq_start():raise InvalidFact('须先分配、预览并确认')
    def spreadsheet(rows,columns):
        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        wb=Workbook(write_only=True);sheet=wb.create_sheet('询价');sheet.append([title for key,title in columns])
        for i,row in enumerate(rows):
            if i>=100000:raise InvalidFact('最多导出10万行，请缩小范围')
            cells=[]
            for key,_title in columns:
                value=row.get(key)
                if isinstance(value,(dict,list)):value=encoded(value)
                if isinstance(value,str):
                    cell=WriteOnlyCell(sheet,value=value[:32767]);cell.data_type='s';value=cell
                cells.append(value)
            sheet.append(cells)
        stream=tempfile.SpooledTemporaryFile(max_size=8<<20)
        try:
            wb.save(stream);size=stream.tell();stream.seek(0)
        except BaseException:
            stream.close();raise
        def chunks():
            with stream:
                while block:=stream.read(1<<16):yield block
        return StreamingResponse(chunks(),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                 headers={'Content-Disposition':'attachment; filename="xunjia.xlsx"','Content-Length':str(size)})
    def streamed_json(payload,field,batch=500):
        """Same bytes as the default JSON response, encoding the large list in batches."""
        def dumps(value):
            return json.dumps(jsonable_encoder(value),ensure_ascii=False,allow_nan=False,separators=(',',':'))
        def body():
            for index,(key,value) in enumerate(payload.items()):
                head=('{' if index==0 else ',')+dumps(key)+':'
                if key!=field:
                    yield (head+dumps(value)).encode();continue
                yield (head+'[').encode()
                for start in range(0,len(value),batch):
                    yield ((',' if start else '')+','.join(dumps(item) for item in value[start:start+batch])).encode()
                yield b']'
            yield b'}'
        return StreamingResponse(body(),media_type='application/json')
    @r.get('/bonds/export')
    def export_bonds(request:Request,filter:str=''):
        spec=parse_filter(filter);rows=market.rows(owner(request),spec)
        if spec['channel']=='qt':
            from ..qt_quotes import COLUMNS
            rows=({**row,**{'qt_'+key:value for key,value in row['qt_fields'].items()}} for row in rows)
            columns=[('code','代码'),('name','债券'),('ibv','bid vol（万）'),('ib','bid底价'),('io','ofr底价'),('iov','ofr vol（万）')]
            columns += [('qt_'+column['key'],column['label']+' ['+column['tag']+']') for column in COLUMNS]
            columns += [('qt_status','QT记录状态')]
        else:
            columns=[('code','代码'),('name','债券'),('ibv','内部bid vol（万）'),('ib','bid底价'),('io','ofr底价'),('iov','内部ofr vol（万）'),
                     ('obs','最优bid方'),('obv','bid vol（万）'),('ob','最优bid'),
                     ('oo','最优ofr'),('oov','ofr vol（万）'),('oos','最优ofr方'),('val_yield','中债估值')]
        return spreadsheet(rows,columns)
    @r.get('/monitor/export')
    def export_messages(request:Request,start:str='',end:str='',peer:str|None=None,scope:Literal['single','all']=Query(...)):
        # 范围必须来自明确选择，缺少对手不能扩大为导出全部。
        if any(len(request.query_params.getlist(k)) > 1 for k in ('scope','peer')):
            raise InvalidFact('请指定唯一导出范围与对手')
        single = scope == 'single' and peer and peer.strip() == peer
        if not single and not (scope == 'all' and peer is None):
            raise InvalidFact('请选择明确的导出对手或全部对手')
        if not start or not end:raise InvalidFact('请选择明确起止日期')
        def stamp(value,last=False):
            d=datetime.fromisoformat(value.replace('Z','+00:00'))
            if d.tzinfo is None:d=d.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
            if last and len(value)==10:d+=timedelta(days=1)
            return d.timestamp()
        lo,hi=stamp(start),stamp(end,True)
        if hi<lo:raise InvalidFact('日期范围错误')
        from ..db import stream_rows
        selected=bound(request)
        requested_context=request.headers.get('X-Xunjia-Context')
        if requested_context and requested_context != selected.get('context_id'):
            raise HTTPException(409,'导出前绑定账号已变化，请刷新后重新选择')
        with store.db.transaction(write=False) as tx:
            cuts={}
            for row in tx.execute("SELECT entity_id,data_json FROM xj2_audit WHERE owner_id=? AND kind='workspace_thread_retired'",(owner(request),)).fetchall():
                cuts[row['entity_id']]=max(cuts.get(row['entity_id'],-1),json.loads(row['data_json'])['through_revision'])
        query='SELECT m.thread_id,m.ingest_revision,m.historical,m.occurred_at,m.direction,m.text FROM xj2_message m JOIN xj2_thread t ON t.thread_id=m.thread_id WHERE t.owner_id=? AND t.account_uid=? AND t.workbench_id=? AND m.occurred_at>=? AND m.occurred_at<?'
        params=[owner(request),selected['account_uid'],selected['workbench_id'],lo,hi]
        if peer:query+=' AND t.peer_uid=?';params.append(peer)
        from itertools import islice
        with closing(stream_rows(store.db,query+' ORDER BY m.occurred_at,m.message_id'+('' if cuts else ' LIMIT 100001'),tuple(params))) as rows:
            visible=(row for row in rows if row['thread_id'] not in cuts or
                row['ingest_revision']>cuts[row['thread_id']] and not row['historical'])
            response=spreadsheet(islice(visible,100001),[('occurred_at','时间'),('direction','方向'),('text','原文')])
        current=bound(request)
        if any(current.get(k) != selected.get(k) for k in ('account_uid','workbench_id','context_id','version')):
            raise HTTPException(409,'生成导出文件期间绑定账号已变化，请重新导出')
        return response
    return r
