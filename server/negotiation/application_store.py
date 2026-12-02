"""Bindings, previews and read projections for the V2 production core only."""
from __future__ import annotations
import json
from copy import deepcopy
from .store import RESET_TERMINAL, decoded_row, Store, encoded, identity
from .prices import InvalidFact
TRANSPORT_RETIRED='TRANSPORT_RETIRED:邮件通道已停用，请切换到文件中转'
def status_label(group, peer=None):
    """One execution-aware status for market, batch and member projections."""
    if group['state']=='HANDOFF':return '待人工确认'
    if group['state']=='CLOSED' or group.get('archived'):return '已放弃'
    if not group['send_allowed']:return '已暂停'
    if peer is None:
        values={status_label(group,p) for p in group.get('peers',[])}
        return next((value for value in ('待核对','待回执','发送失败','询价中','待人工确认','已暂停','已放弃') if value in values),'待询价')
    if not peer['send_allowed']:return '待人工确认' if peer.get('member_handoff_pending') else '已暂停'
    state=peer.get('command_state')
    if state=='UNKNOWN':return '待核对'
    if state in ('QUEUED','PENDING'):return '待回执'
    if state=='FAILED' or state=='CANCELLED' and peer.get('command_kind')=='INITIAL':return '发送失败'
    if peer.get('pending_command_id') and not state:return '待回执'
    return '询价中'

class ApplicationStore(Store):
    def message_trace(self, owner, message_id):
        from .trace import message_trace
        return message_trace(self, owner, message_id)

    @staticmethod
    def _member_handoff_pending(peer, handoffs):
        if peer['send_allowed']:return False
        # HANDOFF atomically stores the pre-control basis and increments only
        # this member's control version once. Any later manual control change
        # invalidates that handoff, without mutating audit records or facts.
        for raw in handoffs.get(peer['member_id'],()):
            try:basis=json.loads(raw)
            except (TypeError,ValueError):continue
            if (isinstance(basis,dict) and basis.get('member_id')==peer['member_id']
                    and type(basis.get('member_control')) is int
                    and basis['member_control']+1==peer['control_version']):return True
        return False

    def binding_for(self, owner):
        with self.db.transaction(write=False) as tx:
            row=tx.execute('SELECT b.*,o.send_allowed FROM xj2_binding b JOIN xj2_owner o ON o.owner_id=b.owner_id WHERE b.owner_id=?',(owner,)).fetchone()
        if not row:return None
        context_id=json.loads(row['config_json']).get('context_id')
        return {'owner_user_id':row['owner_id'],'account_uid':row['account_uid'],
                'workbench_id':row['workbench_id'],'transport':row['transport'],
                'version':row['version'],'bot_enabled':row['send_allowed'],**({'context_id':context_id} if context_id else {})}
    def collector_bindings(self, owner, account_uids, institution_id):
        """Project one catalog snapshot. A foreign reservation hides the claimant's identity."""
        claims = {}
        with self.db.transaction(write=False, snapshot=True) as tx:
            selected = tx.execute('SELECT workbench_id,account_uid,version FROM xj2_binding WHERE owner_id=?',
                                  (owner,)).fetchone()
            scope = "JSON_EXTRACT(config_json,'$.relay_institution_id')"
            if tx.mysql:
                scope = f'JSON_UNQUOTE({scope})'
            for ids, marks in self._chunks(account_uids):
                rows = tx.execute(f"""SELECT account_uid,owner_id,
                    CASE WHEN JSON_VALID(config_json) THEN {scope} END AS institution_id
                    FROM xj2_binding WHERE account_uid IN ({marks})""", tuple(ids))
                for row in rows.fetchall():
                    claimant = row['owner_id']
                    same_institution = bool(institution_id) and row['institution_id'] == institution_id
                    claims[row['account_uid']] = claimant if claimant == owner or same_institution else None
        return dict(selected) if selected else None, claims

    def bind_account(self,owner_user_id,account_uid,workbench_id,transport='oss'):
        for value,label,size in ((owner_user_id,'owner',160),(account_uid,'account',80),(workbench_id,'workbench',160)):
            identity(value,label,size)
        if transport!='oss':raise InvalidFact('Unsupported route')
        with self.write(owner_user_id) as tx:
            occupied=tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?',(account_uid,)).fetchone()
            if occupied and occupied['owner_id']!=owner_user_id:raise InvalidFact('Account already belongs to another trader')
            old=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner_user_id,)).fetchone()
            if old:
                if (old['account_uid'],old['workbench_id'],old['transport'])!=(account_uid,workbench_id,transport):
                    raise InvalidFact('Existing identity/route cannot be replaced by binding; stop and reconcile first')
            else:
                tx.execute('INSERT INTO xj2_binding(owner_id,account_uid,workbench_id,transport,version,config_json) VALUES(?,?,?,?,1,?)',
                           (owner_user_id,account_uid,workbench_id,transport,'{}'))
                tx.execute('UPDATE xj2_owner SET send_allowed=0 WHERE owner_id=?',(owner_user_id,))
        return self.binding_for(owner_user_id)
    def preferences(self,owner):
        with self.db.transaction(write=False) as tx:
            row=tx.execute('SELECT config_json FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        if row is None:raise PermissionError('尚未绑定本人采集账号，请先在账号设置中完成绑定')
        return json.loads(row['config_json'])
    def save_preferences(self,owner,change):
        if not isinstance(change,dict):raise InvalidFact('Preferences must be an object')
        with self.write(owner) as tx:
            binding=self.require_binding(tx,owner)
            current=json.loads(binding['config_json']);current.update(change)
            tx.execute('UPDATE xj2_binding SET config_json=? WHERE owner_id=?',(encoded(current),owner))
        return current
    def require_binding(self,tx,owner):
        row=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
        if row is None:raise PermissionError('尚未绑定本人采集账号，请先在账号设置中完成绑定')
        return dict(row)
    @staticmethod
    def _visible_group_rows(tx, owner, query):
        if not tx.execute('SELECT 1 FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone():return []
        retired = {row['entity_id'] for row in tx.execute("SELECT entity_id FROM xj2_audit WHERE owner_id=? AND kind='workspace_group_retired'", (owner,)).fetchall()}
        return [row for row in tx.execute(query, (owner,)).fetchall() if row['group_id'] not in retired]

    def _member_commands(self,tx,peers):
        pending={p['pending_command_id'] for p in peers if p['pending_command_id']}
        commands={}
        for part,marks in self._chunks(pending):
            commands.update((row['command_id'],row) for row in tx.execute(f'SELECT command_id,state,body_json FROM xj2_command WHERE command_id IN ({marks})',tuple(part)).fetchall())
        latest={}
        for part,marks in self._chunks(p['member_id'] for p in peers if not p['pending_command_id']):
            latest.update((row['member_id'],row) for row in tx.execute(f"""SELECT cm.member_id,c.state,c.body_json FROM xj2_command_member cm
                JOIN xj2_command c ON c.command_id=cm.command_id WHERE cm.member_id IN ({marks}) AND c.command_id=(
                SELECT c2.command_id FROM xj2_command c2 JOIN xj2_command_member m2 ON m2.command_id=c2.command_id
                WHERE m2.member_id=cm.member_id ORDER BY c2.created_at DESC,c2.command_id DESC LIMIT 1)""",tuple(part)).fetchall())
        return {p['member_id']:commands.get(p['pending_command_id']) if p['pending_command_id'] else latest.get(p['member_id']) for p in peers}
    def group_rows(self,owner,*,tx=None):
        if tx is None:
            with self.db.transaction(write=False) as session:return self.group_rows(owner,tx=session)
        rows = self._visible_group_rows(tx, owner, 'SELECT * FROM xj2_group g WHERE owner_id=? AND (NOT EXISTS (SELECT 1 FROM xj2_binding b WHERE b.owner_id=g.owner_id) OR EXISTS (SELECT 1 FROM xj2_peer p JOIN xj2_thread t ON t.thread_id=p.thread_id JOIN xj2_binding b ON b.owner_id=t.owner_id AND b.account_uid=t.account_uid AND b.workbench_id=t.workbench_id WHERE p.group_id=g.group_id AND t.owner_id=g.owner_id)) AND NOT EXISTS (SELECT 1 FROM xj2_peer p JOIN xj2_thread t ON t.thread_id=p.thread_id JOIN xj2_binding b ON b.owner_id=g.owner_id WHERE p.group_id=g.group_id AND (t.owner_id<>b.owner_id OR t.account_uid<>b.account_uid OR t.workbench_id IS NULL OR t.workbench_id<>b.workbench_id)) ORDER BY created_at,group_id')
        peers={}
        for part,marks in self._chunks(row['group_id'] for row in rows):
            for peer in tx.execute(f'SELECT p.*,t.owner_id,t.peer_uid,t.workbench_id,t.account_uid,t.ingest_revision,t.analyzed_revision FROM xj2_peer p JOIN xj2_thread t ON t.thread_id=p.thread_id WHERE p.group_id IN ({marks}) ORDER BY p.member_id',tuple(part)).fetchall():
                peers.setdefault(peer['group_id'],[]).append(dict(peer))
        members=[p for group in peers.values() for p in group]
        ids=[p['member_id'] for p in members]
        latest=self._latest_quotes(tx,ids)
        unresolved=self._unresolved_members(tx,ids)
        handoffs={}
        for part,marks in self._chunks(p['member_id'] for p in members if not p['send_allowed']):
            for row in tx.execute(f"SELECT member_id,basis_json FROM xj2_decision WHERE member_id IN ({marks}) AND state='HANDOFF'",tuple(part)).fetchall():
                handoffs.setdefault(row['member_id'],[]).append(row['basis_json'])
        pending=self._threads_pending(tx,[{**p,'thread_id':p['thread_id']} for p in members])
        commands=self._member_commands(tx,members)
        result=[]
        for row in rows:
            g=decoded_row(row, 'policy', 'boundary', 'valuation', 'plan', 'handoff')
            g['summary']=self._summary(tx,dict(row),latest,[p['member_id'] for p in peers.get(g['group_id'],[])],unresolved)
            g['peers']=[]
            for item in peers.get(g['group_id'],[]):
                item.pop('owner_id')
                item['member_handoff_pending']=self._member_handoff_pending(item,handoffs)
                item['our_quote']=json.loads(item.pop('our_quote_json'))
                item['quotes']={side:quote.dump() for side,quote in latest[item['member_id']].items()}
                item['analysis_pending']=pending[item['thread_id']]
                command=commands[item['member_id']]
                item['command_state']=command['state'] if command else None
                item['command_kind']=json.loads(command['body_json']).get('kind') if command else None
                g['peers'].append(item)
            result.append(g)
        return result
    def projection_version(self,owner):
        """One-column change probe for streaming clients; no business rows are read."""
        with self.db.transaction(write=False) as tx:
            row=tx.execute('SELECT projection_version FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()
        return row['projection_version'] if row else 0
    def snapshot(self,owner):
        # One consistent read view; it never locks the owner row writers serialize on.
        with self.db.transaction(write=False,snapshot=True) as tx:
            owner_row=tx.execute('SELECT * FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()
            if not owner_row:return {'engine':'v22','revision':0,'groups':[],'threads':[],'send_allowed':False}
            groups=self.group_rows(owner,tx=tx)
            threads=[dict(row) for row in tx.execute("""SELECT t.*,
                    (SELECT MAX(m.ingest_revision) FROM xj2_message m WHERE m.thread_id=t.thread_id AND m.historical=0) AS live_rev,
                    (SELECT MAX(a.through_revision) FROM xj2_analysis a WHERE a.thread_id=t.thread_id) AS latest_rev,
                    (SELECT MAX(a.through_revision) FROM xj2_analysis a WHERE a.thread_id=t.thread_id
                     AND a.from_revision=t.analyzed_revision AND a.state='FAILED_REVIEW') AS dead_rev
                FROM xj2_thread t LEFT JOIN xj2_binding b ON b.owner_id=t.owner_id WHERE t.owner_id=? AND
                    ((b.account_uid=t.account_uid AND b.workbench_id=t.workbench_id) OR (b.owner_id IS NULL AND ?=1 AND
                     NOT EXISTS (SELECT 1 FROM xj2_audit r WHERE r.owner_id=t.owner_id AND r.kind='workspace_retired')))
                ORDER BY t.thread_id""",(owner,int(self._allow_unbound_threads))).fetchall()]
            active={p['thread_id'] for g in groups for p in g['peers']}
            cuts=self._workspace_cuts(tx,owner)
            visible=[]
            for t in threads:
                cut=cuts.get(t['thread_id'],-1)
                live=t.pop('live_rev')
                if cut<0 or t['thread_id'] in active or (live is not None and live>cut):visible.append(t)
            pending=self._threads_pending(tx,visible,current=True,cuts=cuts)
            revisions={(t['thread_id'],rev) for t in visible for rev in (t['latest_rev'],t['dead_rev']) if rev is not None}
            details={}
            for part,_ in self._chunks(revisions,200):
                marks=','.join('(? ,?)' for _ in part)
                rows=tx.execute(f'SELECT thread_id,analysis_id,from_revision,through_revision,state,attempts,result_json '
                                f'FROM xj2_analysis WHERE (thread_id,through_revision) IN ({marks})',
                                tuple(value for pair in part for value in pair)).fetchall()
                details.update(((r['thread_id'],r['through_revision']),r) for r in rows)
            for t in visible:
                tid=t['thread_id']
                t['analysis_pending']=pending[tid]
                latest=details.get((tid,t.pop('latest_rev')))
                if latest and latest['through_revision']<=cuts.get(tid,-1):latest=None
                t['analysis_state']=latest['state'] if latest else 'IDLE'
                t['analysis_attempts']=latest['attempts'] if latest else 0
                t['analysis_result']=json.loads(latest['result_json']) if latest else None
                dead=details.get((tid,t.pop('dead_rev')))
                t['analysis_dead_letter']=self._dead_details(dead)
            return {'engine':'v22','revision':owner_row['projection_version'],'groups':groups,
                    'threads':visible,'send_allowed':bool(owner_row['send_allowed'])}
    @staticmethod
    def _page_contexts(tx, rows):
        """只批量读取本次已核验会话的消息。分块兼容 SQLite 的绑定参数上限。"""
        contexts = {}
        for start in range(0, len(rows), 500):
            ids = [row['message_id'] for row in rows[start:start + 500]]
            marks = ','.join('?' for _ in ids)
            sql = f"""SELECT s.message_id,s.member_id,s.relation,g.group_id,g.bond_code,g.plan_json
                      FROM xj2_scope s JOIN xj2_peer p ON p.member_id=s.member_id
                      JOIN xj2_group g ON g.group_id=p.group_id
                      WHERE s.message_id IN ({marks}) AND s.relation<>'REMOVED'
                      ORDER BY s.message_id,s.member_id"""
            for linked in tx.execute(sql, tuple(ids)).fetchall():
                item = dict(linked)
                message_id = item.pop('message_id')
                item['name'] = json.loads(item.pop('plan_json')).get('name', item['bond_code'])
                contexts.setdefault(message_id, []).append(item)
        return contexts

    def raw_page(self,owner,thread_id,*,after_revision=0,limit=200):
        with self.db.transaction(write=False) as tx:
            t=self.require_current_thread(tx,owner,thread_id)
            cutoff=self.workspace_cut(tx,owner,thread_id)
            rows=tx.execute('SELECT * FROM xj2_message WHERE thread_id=? AND ingest_revision>?'+(' AND historical=0' if cutoff>=0 else '')+' ORDER BY ingest_revision LIMIT ?',
                            (thread_id,max(after_revision,cutoff),limit)).fetchall()
            messages=[]
            reset=self._account_reset(tx,owner,t['account_uid'],workbench_id=t.get('workbench_id') or '',applied_only=True)
            cut=json.loads(reset['local_cut_json']) if reset else None
            contexts = self._page_contexts(tx, rows)
            dead = self.dead_letter(tx, t)
            for row in rows:
                item = dict(row)
                item['contexts'] = contexts.get(row['message_id'], [])
                old_reset=bool(cut and (row['ingest_revision']<=cut.get('local_revisions',{}).get(thread_id,0) or row['source_seq']>0 and row['source_seq']<=cut['source_highwater'] or row['historical']))
                item['analysis_state']='RESET_HISTORY' if old_reset else 'ANALYZED' if row['ingest_revision']<=t['analyzed_revision'] else 'QUEUED'
                if not old_reset and any(c['relation'] in ('INVALID','UNRESOLVED') for c in item['contexts']):item['analysis_state']='NEEDS_REVIEW'
                if not old_reset and dead and dead['from_revision']<row['ingest_revision']<=dead['through_revision']:item['analysis_state']='FAILED_REVIEW'
                item['received']=True
                messages.append(item)
            version=tx.execute('SELECT projection_version FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()['projection_version']
        return {'revision':version,'thread':t,'messages':messages,'next_revision':rows[-1]['ingest_revision'] if rows else after_revision}
    def command_rows(self,owner):
        with self.db.transaction(write=False) as tx:
            rows = self._visible_group_rows(tx, owner, 'SELECT c.*,t.peer_uid FROM xj2_command c JOIN xj2_thread t ON t.thread_id=c.thread_id WHERE t.owner_id=? AND (NOT EXISTS (SELECT 1 FROM xj2_binding b WHERE b.owner_id=t.owner_id) OR EXISTS (SELECT 1 FROM xj2_binding b WHERE b.owner_id=t.owner_id AND b.account_uid=t.account_uid AND b.workbench_id=t.workbench_id)) ORDER BY c.created_at,c.command_id')
            return [dict(row) for row in rows]
    def market_overlays(self,owner):
        labelled_groups=[(g,status_label(g)) for g in self.group_rows(owner) if not g['archived']]
        labels={g['bond_code']:label for g,label in labelled_groups}
        try:prefs=self.preferences(owner)
        except PermissionError:prefs={}
        floors=deepcopy(prefs.get('floors',{}))
        for group,label in labelled_groups:
            if group['state']=='CLOSED':continue
            code=group['bond_code']
            entry=floors.setdefault(code,{})
            entry.setdefault('instructions',[]).append({
                'group_id':group['group_id'],'our_side':group['our_side'],
                'target_volume':group['target_volume'],'trade_day':group['trade_day'],
                'opening_yield_pct':group['plan'].get('opening_yield_pct'),
                'boundary':deepcopy(group['boundary']),
                'state':group['state'],'status':label,
            })
        return labels,floors
    def switch_transport(self,owner,route,expected_version):
        if route!='oss':raise InvalidFact('Unsupported transport')
        with self.write(owner) as tx:
            b=self.require_binding(tx,owner)
            if b['version']!=expected_version:raise InvalidFact('Binding version changed')
            if route==b['transport']:return
            reset=self._account_reset(tx,owner,b['account_uid'])
            if reset and reset['state'] not in RESET_TERMINAL:raise InvalidFact('SESSION_RESET_IN_PROGRESS:'+reset['state'])
            control=tx.execute('SELECT send_allowed FROM xj2_owner WHERE owner_id=?',(owner,)).fetchone()
            pending=tx.execute("SELECT c.command_id FROM xj2_command c JOIN xj2_group g ON g.group_id=c.group_id JOIN xj2_thread t ON t.thread_id=c.thread_id WHERE g.owner_id=? AND t.account_uid=? AND t.workbench_id=? AND c.state IN ('QUEUED','PENDING','UNKNOWN') AND NOT (c.state IN ('PENDING','UNKNOWN') AND g.archived=1 AND EXISTS (SELECT 1 FROM xj2_session_reset r WHERE r.owner_id=t.owner_id AND r.account_uid=t.account_uid AND r.workbench_id=t.workbench_id AND r.state='complete' AND r.account_epoch>c.account_epoch AND r.created_at>=c.created_at)) LIMIT 1",(owner,b['account_uid'],b['workbench_id'])).fetchone()
            if control['send_allowed'] or pending:raise InvalidFact('Stop sending and reconcile pending commands before route switch')
            tx.execute('UPDATE xj2_binding SET transport=?,version=version+1 WHERE owner_id=?',(route,owner))
            tx.execute('UPDATE xj2_owner SET control_version=control_version+1 WHERE owner_id=?',(owner,))
            self.audit(tx,owner,'transport_switched',b['account_uid'],{'from':b['transport'],'to':route})
