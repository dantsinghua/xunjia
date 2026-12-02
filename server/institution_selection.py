"""Institution-visible discovery with one account per authenticated workspace."""
from __future__ import annotations
import json
import sqlite3
from contextlib import contextmanager
from pymysql import err as mysql_errors
import uuid
from relay.gateway_paths import CONTRACT
from relay.protocol import token
from . import account_claims
from .institution_claim_channel import managed

class SelectionConflict(ValueError):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def _occupied(claimant=None):
    by = f'用户 {claimant}' if claimant else '其他用户'
    return SelectionConflict('COLLECTOR_ACCOUNT_OCCUPIED',f'该企点号已被{by}占用，请选择其他账号或刷新目录。')


def _binding_changed():
    return SelectionConflict('BINDING_CHANGED','当前选择已变化，请刷新目录后重试。')


class InstitutionSelection:
    def __init__(self, repository, transport, runtime):
        self.repository,self.transport,self.institution=repository,transport,runtime
        self._lock=runtime._lock

    @staticmethod
    def _matches(selected, wb, uid):
        return bool(selected and (selected['workbench_id'],selected['account_uid'])==(wb,uid))

    def _visible(self, row, owner, current):
        claim=account_claims.advertised_claim(row.get('claim'))
        if claim is None:return False
        if claim['state']=='legacy':return current
        return claim['state']=='free' or (claim['consumer_id'],claim['holder_id'])==(self.institution.claims.consumer_id(owner),owner)

    def _state(self, owner, prefs, wb, row):
        switch=prefs.get('claim_switch',{}).get('state')
        if switch:return 'conflict' if switch=='conflict' else 'claim_pending'
        record=prefs.get(account_claims.KEY,{})
        if record.get('state') in ('conflict','occupied','released','unsupported'):
            return 'conflict'
        if self.institution.claims.allowed(owner,wb,row['account_uid'],prefs,row) and record:
            return 'claimed'
        return 'claim_pending'

    def _record_check(self, tx, owner, binding, book, route='oss'):
        row=tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        preferences=json.loads(row['config_json'])
        checks=preferences.setdefault('collector_directory_checks',{})
        checks[route]={'workbench_id':binding['workbench_id'],'account_uid':binding['account_uid'],
                       'version':binding['version'],'stale':bool(book.get('stale',True)),
                       'updated_at':book.get('updated_at'),'checked_at':self.repository.clock(),
                       'publication_id':book.get('publication_id'),'publication_hash':book.get('publication_hash')}
        tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',
                   (json.dumps(preferences,ensure_ascii=False,separators=(',',':')),owner))

    @property
    def configured(self):return True

    def _ready(self):
        if not self.institution.configured:raise ValueError("请先保存本机构文件中转配置")

    def catalog(self, owner, *, refresh=False):
        if refresh and self.institution.configured:self.institution.tick()
        with self._lock:
            directory = self.institution.directory if self.institution.configured else None
            institution_id = self.institution.keys.institution_id if directory is not None else None
        if directory is None:
            current=self.repository.binding_for(owner)
            selected={k:current[k] for k in ("workbench_id","account_uid","version")} if current else None
            return {"workbenches":[],"selected":selected,"note":"请先保存机构文件中转连接"}
        try:
            waiting=self.institution.claims.sync_directory(owner,opening=True)
            self.institution._recovered('claim_directory')
        except Exception as exc:
            waiting=None
            self.institution._failed('claim_directory',exc)
        result=self.institution.claims.catalog(owner)
        books = [{**book, 'accounts':[row for row in book['accounts'] if row.get('channel')=='qidian']}
                 for book in result['workbenches']]
        books = [book for book in books if book['accounts']]
        uids = {row['account_uid'] for book in books for row in book['accounts']}
        selected, claims = self.repository.collector_bindings(owner, uids, institution_id)
        prefs=self.repository.preferences(owner) if selected else {}
        for book in books:
            rows=[]
            for item in book['accounts']:
                wb,uid=book['workbench_id'],item['account_uid']
                current=self._matches(selected,wb,uid)
                if managed(item) and (waiting is None or wb in waiting) and not current:continue
                occupancy='free' if uid not in claims else 'self' if claims[uid]==owner else 'other'
                row={**item,'occupied_by':claims.get(uid),'occupancy':occupancy}
                if managed(item) or (current and account_claims.KEY in prefs):
                    if not self._visible(item,owner,current) or occupancy=='other':
                        if current:selected={**selected,'claim_state':'conflict'}
                        continue
                    if current:
                        row['claim_state']=self._state(owner,prefs,wb,row)
                        selected={**selected,'claim_state':row['claim_state']}
                    elif item['claim']['state']=='occupied':
                        row['occupancy']='self'
                elif not current or not prefs.get('context_ready') or prefs.get('relay_key_confirmation_pending'):
                    row['select_blocked']='claim_upgrade_required'
                rows.append(row)
            book['accounts']=rows
        result = {**result, 'workbenches':[book for book in books if book['accounts']],
                  'directory_pending':waiting is None or bool(waiting)}
        with self._lock:
            if self.institution.directory is not directory or self.institution.keys.institution_id != institution_id:
                raise ValueError('机构目录已变化，请刷新后重试。')
            failures=sorted(set(str(value)[:120] for value in self.institution.errors.values()))
        return {**result,"selected":selected,"refresh_error":("文件中转接收未完成："+", ".join(failures)) if failures else "","note":"目录按10秒心跳更新，超过60秒标记心跳过期；企点登录状态以采集端原生界面核验为准"}

    def require_online(self, owner):
        self._ready();b=self.repository.binding_for(owner)
        if not b:raise ValueError("请先选择当前工作台使用的企点号")
        channel=self.institution.availability(b["workbench_id"],b["account_uid"],owner=owner)
        if not channel["ready"]:raise ValueError(channel["hint"])
        return b

    def require_local_binding(self, owner):
        self._ready()
        if not self.institution._configuration_current():
            raise ValueError("文件中转配置已变化，请重新读取并应用配置")
        binding = self.repository.binding_for(owner)
        if not binding:raise ValueError("请先选择当前工作台使用的企点号")
        preferences = self.repository.preferences(owner)
        if (preferences.get('relay_contract') != CONTRACT
                or preferences.get('relay_institution_id') != self.institution.keys.institution_id):
            raise ValueError("机构配置已变化，请重新选择当前账号")
        return binding

    def contacts(self, owner, *, refresh=False):
        self._ready();b=self.repository.binding_for(owner)
        if not b:raise ValueError("请先选择当前工作台使用的企点号")
        row=self.institution.claims.account(owner,b['workbench_id'],b['account_uid'])
        permitted=self.institution.claims.holds_account(owner,b['workbench_id'],b['account_uid'],self.repository.preferences(owner),row)
        if refresh:
            if not permitted:raise ValueError("采集端尚未确认本账号占用，通讯录同步正在等待授权")
            self.require_online(owner)
            adapter=self.institution.current_adapter(owner)
            if adapter is None:raise ValueError("当前账号尚未完成接入，请保存选择；未提交同步请求")
            adapter.publish_manifest({"contract":CONTRACT,"op":"sync_contacts","organization":True,"request_id":uuid.uuid4().hex})
        book=self.institution.claims.contacts(owner,b["workbench_id"],b["account_uid"])
        if not permitted:book={**book,'contacts':[],'friends_updated_at':None}
        with self.repository.write(owner) as tx:
            current=self.repository.require_binding(tx,owner)
            if any(current[k]!=b[k] for k in ("account_uid","workbench_id","version")):
                raise ValueError("当前账号已变化，请重新读取通讯录")
            self._record_check(tx,owner,current,book)
        if refresh:book["refresh_requested"]=True;book["note"]="同步请求已提交，等待采集端回传；旧业务不会迁入"
        return book

    def freshness(self, owner):
        self._ready();b=self.repository.binding_for(owner)
        if not b:raise ValueError("尚未选择企点号")
        row=self.institution.claims.account(owner,b["workbench_id"],b["account_uid"])
        return {"updated_at":row["updated_at"] if row else None,"stale":not bool(row and row["available"]),"publication_id":"presence-"+str(row["updated_at"] if row else 0),"publication_hash":"","offline_seconds":60}

    def check(self, owner):return self.contacts(owner)

    def _candidate(self, owner, body):
        self._ready()
        if not isinstance(body,dict) or set(body)!={"workbench_id","account_uid","expected_version"}:raise ValueError("请选择目录中的工作台和企点号并提交版本")
        wb,uid,version=body["workbench_id"],body["account_uid"],body["expected_version"]
        token(wb);token(uid)
        if len(wb)>160 or len(uid)>80 or type(version) is not int or version<0:raise ValueError("账号或版本格式无效")
        current, claims=self.repository.collector_bindings(owner,[uid],self.institution.keys.institution_id)
        if (current["version"] if current else 0)!=version:raise _binding_changed()
        row=self.institution.claims.account(owner,wb,uid)
        if row is not None and row.get('channel')!='qidian':raise ValueError('询价工作台只允许选择企点账号')
        channel=self.institution.availability(wb,uid,owner=owner)
        if not channel["ready"]:raise ValueError(channel["hint"])
        if "negotiation-v22-watermark" not in row.get("capabilities",[]):raise ValueError("采集端尚未就绪，不能创建发送通道")
        if uid in claims and claims[uid]!=owner:raise _occupied(claims[uid])
        same=self._matches(current,wb,uid)
        if managed(row):
            if not self._visible(row,owner,same):raise _occupied()
        else:
            prefs=self.repository.preferences(owner) if same else {}
            if (not prefs.get('context_ready') or prefs.get('relay_key_confirmation_pending') or account_claims.KEY in prefs
                    or prefs.get('relay_institution_id')!=self.institution.keys.institution_id):
                raise SelectionConflict('ACCOUNT_CLAIM_UPGRADE_REQUIRED','请先升级采集端以确认账号占用，原工作区已保留')
        return wb,uid,version,current

    @contextmanager
    def _write_selection(self, owner):
        try:
            with self.repository.write(owner) as tx:
                yield tx
        except (sqlite3.OperationalError, mysql_errors.OperationalError) as exc:
            # Owners and account slots may be claimed from different web processes.
            sqlite_code = getattr(exc,'sqlite_errorcode',0) & 255
            if sqlite_code in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED) or exc.args[:1] in ((1205,),(1213,)):
                raise _binding_changed() from exc
            raise

    @staticmethod
    def _reserve(tx, owner, wb, uid, old, reset, preferences):
        if old:
            sql = "UPDATE xj2_binding SET account_uid=?,workbench_id=?,transport='oss',version=version+?,config_json=? WHERE owner_id=?"
            args = (uid,wb,int(reset),json.dumps(preferences,ensure_ascii=False),owner)
        else:
            retired=tx.execute("SELECT data_json FROM xj2_audit WHERE owner_id=? AND kind='workspace_retired'",(owner,)).fetchall()
            version=max((json.loads(row['data_json']).get('binding_version',0) for row in retired),default=0)+1
            sql = "INSERT INTO xj2_binding(owner_id,account_uid,workbench_id,transport,version,config_json) VALUES(?,?,?,'oss',?,?)"
            args = (owner,uid,wb,version,json.dumps(preferences,ensure_ascii=False))
        try:
            tx.execute(sql,args)
        except (sqlite3.IntegrityError, mysql_errors.IntegrityError) as exc:
            sqlite_duplicate = getattr(exc,'sqlite_errorcode',0) in (sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,sqlite3.SQLITE_CONSTRAINT_UNIQUE)
            if sqlite_duplicate or exc.args[:1]==(1062,):
                raise SelectionConflict('BINDING_CHANGED','企点账号归属已变化，请刷新目录后重试。') from exc
            raise
        if not old:
            tx.execute("UPDATE xj2_owner SET send_allowed=0 WHERE owner_id=?",(owner,))

    def _stage_switch(self, owner, body, previous, old_prefs, target):
        with self._write_selection(owner) as tx:
            old=self.repository.require_binding(tx,owner)
            if json.loads(old['config_json'])!=old_prefs or old['version']!=body['expected_version']:
                raise _binding_changed()
            prefs=dict(old_prefs)
            existing=prefs.get('claim_switch')
            if existing and existing['body']!=body and existing.get('state')!='conflict':
                raise SelectionConflict('ACCOUNT_CLAIM_PENDING','上一次选号正在等待采集端确认')
            if not existing or existing.get('state')=='conflict':
                prefs['claim_switch']={'body':dict(body),'prefs':target,'state':'pending'}
                rec=prefs.get(account_claims.KEY,{})
                if rec.get('state')=='pending':
                    raise SelectionConflict('ACCOUNT_CLAIM_PENDING','原号的占用请求正在等待采集端确认')
                if rec.get('state')=='held':
                    prefs['claim_release']={'state':'pending','request':{
                        'contract':CONTRACT,'op':'release_account','request_id':uuid.uuid4().hex,
                        'consumer_id':self.institution.claims.consumer_id(owner),'holder_id':owner,
                        'context_id':prefs['context_id'],'expected_generation':rec['grant_generation']}}
                tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(json.dumps(prefs),owner))
                self.repository.audit(tx,owner,'institution_account_switch_requested',body['account_uid'],
                    {'workbench_id':body['workbench_id'],'expected_version':body['expected_version']})
        self.institution.install(owner,previous['workbench_id'],previous['account_uid'])
        binding=self.repository.binding_for(owner)
        return {'binding':binding,'selected':previous,'claim_state':'claim_pending','contacts':None,
                'connected':False,'reset':False,'send_ready':False,'note':'正在等待采集端确认换号，原工作区已保留'}

    def _complete_switch(self,owner,old_wb,old_uid):
        from .fresh_state import clear_workspace
        with self._lock,self._write_selection(owner) as tx:
            old=self.repository.require_binding(tx,owner)
            prefs=json.loads(old['config_json'])
            intent=prefs.get('claim_switch')
            if not self._matches(old,old_wb,old_uid) or not intent or intent['state']!='pending':return
            if prefs.get('claim_release',{}).get('state','released')!='released':return
            body,target=intent['body'],intent['prefs']
            wb,uid=body['workbench_id'],body['account_uid']
            row=self.institution.claims.account(owner,wb,uid)
            if (old['version']!=body['expected_version'] or not row or not row['available']
                    or not self.institution.claims.allowed(owner,wb,uid,target,row)):return
            claimant=tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?',(uid,)).fetchone()
            if claimant and claimant['owner_id']!=owner:return
            book=self.institution.claims.contacts(owner,wb,uid)
            counts=clear_workspace(tx,owner,clock=self.repository.clock)
            self._reserve(tx,owner,wb,uid,old,True,target)
            self._record_check(tx,owner,self.repository.require_binding(tx,owner),book)
            self.repository.audit(tx,owner,'workspace_reset',uid,{'workbench_id':wb,'contract':CONTRACT,'retained_counts':counts})
        self.institution.install(owner,wb,uid)

    def select(self, owner, body):
        from .fresh_state import clear_workspace
        with self._lock:
            wb,uid,version,previous=self._candidate(owner,body)
            book=self.institution.claims.contacts(owner,wb,uid)
            old_adapter=self.institution.current_adapter(owner)
            old_prefs=self.repository.preferences(owner) if previous else {}
            same=bool(previous and (previous["workbench_id"],previous["account_uid"])==(wb,uid))
            reset=bool(previous and (not same or old_prefs.get("relay_contract")!=CONTRACT
                or old_prefs.get("relay_institution_id")!=self.institution.keys.institution_id
                or not old_prefs.get("context_id")))
            fresh=not previous or reset
            preferences=dict(old_prefs) if not fresh else {}
            if fresh:
                preferences.update(context_id=uuid.uuid4().hex,context_version=max(int(self.repository.clock()*1000000),int(old_prefs.get("context_version",0))+1),
                    context_started_at=self.repository.clock(),context_ready=False)
            preferences.update(self.institution._credential_tags(self.institution.config,self.institution.keys))
            preferences.update(relay_contract=CONTRACT,relay_institution_id=self.institution.keys.institution_id,
                collector_account_id=self.institution.claims.account(owner,wb,uid)["account_id"])
            row=self.institution.claims.account(owner,wb,uid)
            claiming=managed(row) or (same and account_claims.KEY in old_prefs)
            if same and old_prefs.get('claim_switch',{}).get('state')=='pending':
                raise SelectionConflict('ACCOUNT_CLAIM_PENDING','换号正在等待采集端确认')
            if same and old_prefs.get('claim_switch',{}).get('state')=='conflict':
                preferences.pop('claim_switch',None)
                preferences.pop('claim_release',None)
                if preferences.get(account_claims.KEY,{}).get('state')=='released':
                    preferences.update(context_id=uuid.uuid4().hex,context_ready=False,
                        context_version=max(int(self.repository.clock()*1000000),preferences['context_version']+1),
                        context_started_at=self.repository.clock())
            if claiming:
                if not managed(row):raise ValueError('当前采集目录尚未提供占用状态，请刷新后重试')
                preferences,request=account_claims.begin_claim(preferences,self.institution.claims.consumer_id(owner),
                    owner,wb,uid,row.get('claim'),allow_legacy=same and not reset)
                if request:
                    preferences={**preferences,'context_ready':False}
                    if not previous:preferences['account_claim_provisional']=True
                    book={**book,'contacts':[],'friends_updated_at':None}
                elif preferences.get(account_claims.KEY,{}).get('state')!='held':raise _occupied()
            if previous and not same and (claiming or account_claims.KEY in old_prefs):
                return self._stage_switch(owner,body,previous,old_prefs,preferences)
            staged=self.institution.adapter(owner,wb,uid,preferences=preferences)
            with self._write_selection(owner) as tx:
                old=tx.execute("SELECT * FROM xj2_binding WHERE owner_id=?",(owner,)).fetchone()
                if (int(old["version"]) if old else 0)!=version:raise _binding_changed()
                if old and json.loads(old['config_json'])!=old_prefs:raise _binding_changed()
                claimant=tx.execute("SELECT owner_id FROM xj2_binding WHERE account_uid=?" + (' FOR UPDATE' if tx.mysql else ''),(uid,)).fetchone()
                if claimant and claimant["owner_id"]!=owner:raise _occupied()
                if not self.institution.online(wb,uid,owner=owner):raise ValueError("采集端状态已变化，请刷新后重试")
                retained=clear_workspace(tx,owner,clock=self.repository.clock) if reset else {}
                self._reserve(tx,owner,wb,uid,old,reset,preferences)
                current=self.repository.require_binding(tx,owner);self._record_check(tx,owner,current,book)
                self.repository.audit(tx,owner,"workspace_reset" if reset else "institution_account_selected",uid,
                    {"workbench_id":wb,"contract":CONTRACT,"retained_counts":retained})
            self.institution.attach(owner,uid,staged)
            if reset and old_adapter is not None:self.institution.retire_context(old_adapter,notify=not same)
            if claiming:
                try:self.institution.claims.progress(owner,wb,uid)
                except Exception as exc:self.institution._failed('claim:'+uid,exc)
            elif fresh:self.institution.request_context(staged)
            binding=self.repository.binding_for(owner)
            if binding is None:raise _occupied()
            binding={**binding,"context_id":preferences["context_id"]}
            state={'claim_state':self._state(owner,self.repository.preferences(owner),wb,row)} if claiming else {}
            return {**state,"binding":{**binding,**state},"selected":{**{k:binding[k] for k in ("workbench_id","account_uid","version")},**state},
                "contacts":book,"connected":True,"reset":reset,"retained_counts":retained,
                "send_ready":bool(staged.context_ready),"note":"已归档旧工作区并切换账号；历史事实和待核对记录保留，不会重发旧任务" if reset else "已保存选择并读取通讯录"}

    def files(self, owner, *, before=None, limit=50):
        import hashlib
        from pathlib import PurePosixPath
        from relay.protocol import ProtocolError
        b=self.require_online(owner)
        if type(limit) is not int or not 1<=limit<=100:raise ValueError("文件分页大小无效")
        if before is not None and (type(before) is not int or not 1<=before<=9223372036854775807):raise ValueError("文件分页游标无效")
        adapter=self.institution.current_adapter(owner)
        if adapter is None:raise ValueError("当前账号尚未完成接入，请保存选择")
        cursor=before if before is not None else 9223372036854775807
        items=[]; scanned=0; exhausted=False
        # Both lanes are local retained journals. Reading never consumes a queue.
        query="""SELECT seq*2 AS id,name,blob,state,received_at,0 AS outgoing FROM fg_download
            WHERE scope=? AND blob IS NOT NULL AND seq*2<?
            UNION ALL SELECT rowid*2+1 AS id,NULL AS name,blob,NULL AS state,NULL AS received_at,1 AS outgoing
            FROM tx_packet WHERE scope=? AND rowid*2+1<? ORDER BY id DESC LIMIT ?"""
        with adapter.store.db() as db:
            while len(items)<limit+1 and scanned<512:
                rows=db.execute(query,(adapter.store.scope,cursor,adapter.store.scope,cursor,min(8,512-scanned))).fetchall()
                if not rows:exhausted=True;break
                for row in rows:
                    cursor=row["id"];scanned+=1
                    try:
                        blob=bytes(row["blob"]);env=adapter.codec._authenticated(blob)
                        adapter.codec._validate(env,allow_expired=True)
                        if env["kind"]=="manifest" and env["payload"].get("op") in ("activate_context","context_ready","data_ack"):continue
                    except (ProtocolError,ValueError,TypeError):continue
                    if row["outgoing"]:
                        identity=hashlib.sha256(blob).hexdigest()
                        upload=db.execute("SELECT state FROM fg_upload WHERE scope=? AND id=?",(adapter.store.scope,identity)).fetchone()
                        if upload is None or env["kind"] not in adapter.outgoing_kinds:continue
                        name="xunjia-v22-"+env["kind"]+"-"+identity[:32]+".bin"
                        state=upload["state"];received=None;lane="down"
                    else:
                        if env["kind"] not in adapter.incoming_kinds:continue
                        name=row["name"];state=row["state"];received=row["received_at"];lane="up"
                    if not isinstance(name,str):continue
                    items.append({"id":row["id"],"name":name,"extension":PurePosixPath(name).suffix,
                        "kind":env["kind"],"lane":lane,"source_created_at":env["created_at"],
                        "received_at":received,"state":state,"upload_state":state if lane=="down" else None,
                        "receive_state":state if lane=="up" else None})
                    if len(items)>limit:break
        current=self.repository.binding_for(owner)
        if not current or any(current[k]!=b[k] for k in ("account_uid","workbench_id","version")):
            raise ValueError("\u91c7\u96c6\u7aef\u9009\u62e9\u5df2\u53d8\u5316\uff0c\u8bf7\u91cd\u65b0\u8bfb\u53d6\u6587\u4ef6\u8bb0\u5f55")
        next_before=items[limit-1]["id"] if len(items)>limit else cursor if not exhausted else None
        return {"items":items[:limit],"next_before":next_before,"workbench_id":b["workbench_id"],
                "account_uid":b["account_uid"],"scope":"retained_authenticated_files"}


    def history(self, owner, *, before=None, limit=50, peer=None):
        b=self.require_local_binding(owner)
        result=self.institution.archive.page(b["workbench_id"],b["account_uid"],before=before,limit=limit,peer=peer)
        current=self.require_local_binding(owner)
        if any(current[k]!=b[k] for k in ("workbench_id","account_uid","version")):raise ValueError("Selected account changed during history read")
        return {**result,"workbench_id":b["workbench_id"],"account_uid":b["account_uid"],"binding_version":b["version"]}

    def media(self, owner, sha256):
        b=self.require_local_binding(owner)
        result=self.institution.archive.media(b["workbench_id"],b["account_uid"],sha256)
        current=self.require_local_binding(owner)
        if any(current[k]!=b[k] for k in ("workbench_id","account_uid","version")):raise ValueError("Selected account changed during media read")
        return result
