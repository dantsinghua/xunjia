"""Operator-supervised Qidian handoff. It stages a request; only the normal collector may confirm it."""
from __future__ import annotations
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from relay.gateway_paths import CONTRACT
from relay.protocol import digest as wire_digest

# The signed release approves one reviewed case file, without including customer identifiers.
CASE_SHA256 = '02a7cd552396759b3bcdbbfe471b8f08f8501cf4abe1c9697cea0e41856a48e5'
WHEEL_SHA256 = 'cfda669badef1499e0bfde5246016de97c8b3095b2a81f08fa0b7c6f0506b125'
HOST_SHA256 = 'a9456b59ec99816824a84691749c343fdb9f41beaf18f1f3b62160f22a517100'
INTERMEDIATE_BUILD = 'b5e71ef53419ab35f6d9f1a7420e616aaa4306927da44ffb407dbf694099fe69'
BASE_BUILD = '5959da367043c2b0be8d66fa6cafef1f9988beb3630181814507bbabad1c4597'
MONITOR_BASE_BUILD = 'b3b8dc9e192d3c6bf4322586e6df3ef7c04a508878611f4cd1d94cf304d7f778'
HANDOFF_BUILDS = (BASE_BUILD, INTERMEDIATE_BUILD, MONITOR_BASE_BUILD)
MONITOR_RECEIPT_PREDECESSORS = (MONITOR_BASE_BUILD, INTERMEDIATE_BUILD)
OPERATION = 'qidian-handoff-' + CASE_SHA256[:24]
AUDIT_KIND = 'collector_context_handoff'

class Hold(ValueError):
    pass

def require(condition, code):
    if not condition:
        raise Hold(code)

def sha(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()

def read_record(folder, name):
    directory = folder.lstat()
    require(folder.resolve()==folder and stat.S_ISDIR(directory.st_mode) and directory.st_uid==0
            and not directory.st_mode & 0o077, 'REVIEW_DIRECTORY_UNSAFE')
    with os.fdopen(os.open(folder/name, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        s=os.fstat(stream.fileno())
        require(stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode)==0o600 and s.st_uid==0 and s.st_nlink==1,
                'REVIEW_FILE_UNSAFE')
        data=stream.read(65537)
    require(len(data)<=65536, 'REVIEW_FILE_TOO_LARGE')
    return data

@dataclass(frozen=True)
class Case:
    schema: str
    owner: str
    uid: str
    workbench: str
    prior_build: str
    previous_version: int
    previous_context_sha256: str
    physical_version: int
    physical_context_sha256: str
    source_owner: str
    local_retirement_sha256: str
    field_observation_sha256: str

    @classmethod
    def load(cls, folder):
        data=read_record(folder, 'case.json')
        require(sha(data)==CASE_SHA256,'UNREGISTERED_HANDOFF_CASE')
        return cls(**json.loads(data))

    def evidence(self, folder, now):
        source=read_record(folder, 'retired.json')
        require(sha(source)==self.local_retirement_sha256, 'SOURCE_RETIREMENT_NOT_REVIEWED')
        s=json.loads(source)
        require(s['retirement_status']=='ENFORCED_IN_LOCAL_NORMAL_ENTRY' and s['source_owner']==self.source_owner
                and s['all_four_historical_command_results_matched'] is True, 'SOURCE_RETIREMENT_INCOMPLETE')
        body=read_record(folder, 'collector.json')
        w=json.loads(body)
        require(w.get('schema')=='qidian-handoff-observation-v1' and w.get('uid')==self.uid
                and w.get('workbench')==self.workbench and w.get('context_sha256')==self.physical_context_sha256
                and w.get('version')==self.physical_version, 'PHYSICAL_CONTEXT_CHANGED')
        require(w.get('runtime_wheel_sha256')==WHEEL_SHA256 and w.get('host_sync_sha256')==HOST_SHA256
                and w.get('challenge_basis') in ('observed_current_process_echo','running_full_host_matches_exercised_digest')
                and type(w.get('pid')) is int and w['pid']>0
                and all(w.get(k) is True for k in ('process_source_verified','single_live_slot','collector_lease_held')),
                'DESKTOP_RUNTIME_NOT_VERIFIED')
        require(type(w.get('observed_at')) in (int,float) and 0<=now-w['observed_at']<=600, 'DESKTOP_EVIDENCE_EXPIRED')
        require(all(type(w.get(k)) is int and w[k]==0 for k in ('queued','pending','unknown','unresolved_native','unresolved_transport','unresolved_resets')),
                'DESKTOP_UNRESOLVED')
        return sha(source),sha(body)

    def read(self, tx, *, lock=False):
        suffix=' FOR UPDATE' if lock and tx.mysql else ''
        owner=tx.execute('SELECT send_allowed FROM xj2_owner WHERE owner_id=?'+suffix,(self.owner,)).fetchone()
        row=tx.execute('SELECT * FROM xj2_binding WHERE account_uid=?'+suffix,(self.uid,)).fetchone()
        require(owner and row and (row['owner_id'],row['workbench_id'],row['transport'])==(self.owner,self.workbench,'oss'),
                'BINDING_OWNER_OR_WORKBENCH_CHANGED')
        p=json.loads(row['config_json'])
        require(p.get('relay_contract')==CONTRACT and re.fullmatch('[0-9a-f]{32}',p.get('relay_wire_epoch',''))
                and re.fullmatch('[0-9a-f]{32}',p.get('relay_institution_id','')), 'BINDING_CONTRACT_UNEXPECTED')
        receipts=tx.execute('SELECT data_json FROM xj2_audit WHERE owner_id=? AND kind=? AND entity_id=?'+suffix,
                            (self.owner,AUDIT_KIND,OPERATION)).fetchall()
        require(len(receipts)<=1,'AMBIGUOUS_OPERATION')
        return row,p,bool(owner['send_allowed']),json.loads(receipts[0]['data_json']) if receipts else None

    def unsettled(self, tx):
        rows=tx.execute("SELECT c.state,COUNT(*) n FROM xj2_command c JOIN xj2_thread t ON c.thread_id=t.thread_id "
                        "WHERE t.account_uid=? AND c.state IN ('QUEUED','PENDING','UNKNOWN') GROUP BY c.state",(self.uid,)).fetchall()
        result={k:0 for k in ('QUEUED','PENDING','UNKNOWN')}
        result.update({r['state']:int(r['n']) for r in rows})
        result['open_reset']=int(tx.execute("SELECT COUNT(*) n FROM xj2_session_reset WHERE account_uid=? "
                                            "AND state NOT IN ('complete','superseded')",(self.uid,)).fetchone()['n'])
        return result

    def observe(self, tx, build, *, receipt_predecessor=None):
        row,p,sending,receipt=self.read(tx)
        return dict(owner=self.owner,uid=self.uid,workbench=self.workbench,binding_version=row['version'],
                    version=p.get('context_version'),context_sha256=sha(p['context_id']),send_allowed=sending,
                    renewal_pending=p.get('relay_key_confirmation_pending') is True,manual_fence_open=bool(p.get('manual_fence_sync')),
                    unsettled=self.unsettled(tx),status=self.receipt_state(row,p,receipt,build,receipt_predecessor=receipt_predecessor) if receipt else 'NOT_PREPARED')

    def receipt_state(self, row, p, receipt, build, *, receipt_predecessor=None):
        target=receipt.get('target_build')
        # A lone b3 identifier is insufficient: only the installed script can
        # attest both previous releases and both rollback edges back to 5959.
        inherited = target != build and (
            receipt_predecessor == INTERMEDIATE_BUILD and target == INTERMEDIATE_BUILD
            or receipt_predecessor == MONITOR_RECEIPT_PREDECESSORS and target in MONITOR_RECEIPT_PREDECESSORS
        )
        if inherited:
            desktop=receipt.get('desktop_sha256')
            require(receipt.get('source_sha256')==self.local_retirement_sha256 and isinstance(desktop,str)
                    and re.fullmatch('[0-9a-f]{64}',desktop),'OPERATION_NO_LONGER_CURRENT')
        require(receipt.get('operation')==OPERATION and (target==build or inherited) and
                receipt.get('binding_version')==row['version'] and receipt.get('context_sha256')==sha(p['context_id']) and
                receipt.get('challenge_sha256')==sha(p['relay_wire_epoch']) and p.get('context_version')==self.physical_version+1,
                'OPERATION_NO_LONGER_CURRENT')
        if p.get('context_ready') is True and not p.get('relay_key_confirmation_pending'):
            return 'SERVICE_CONFIRMED'
        require(p.get('context_ready') is False and p.get('relay_key_confirmation_pending') is True,'INCONSISTENT_RECEIPT')
        return 'WAITING_FOR_COLLECTOR'

    def preconditions(self, p, sending, counts):
        require(p.get('context_version')==self.previous_version and sha(p['context_id'])==self.previous_context_sha256
                and p.get('relay_key_confirmation_pending') is True,'ORIGINAL_RENEWAL_CHANGED')
        require(not p.get('manual_fence_sync'),'MANUAL_FENCE_OPEN')
        require(not sending,'SEND_GATE_OPEN')
        require(not any(counts.values()),'UNRESOLVED_BUSINESS_OR_RESET')

    def prepare(self, tx, build, check_barriers, clock=time.time, *, receipt_predecessor=None):
        row,p,sending,receipt=self.read(tx,lock=True)
        if receipt:return self.receipt_state(row,p,receipt,build,receipt_predecessor=receipt_predecessor)
        self.preconditions(p,sending,self.unsettled(tx))
        source_sha,desktop_sha=check_barriers(row,p)
        require(source_sha==self.local_retirement_sha256 and re.fullmatch('[0-9a-f]{64}',desktop_sha),'EVIDENCE_MISMATCH')
        now=clock()
        # Exactly V+1 makes an intervening different native owner of V+1 or later unconditionally win.
        require(self.previous_version<self.physical_version and self.physical_version+1<=int((now+60)*1e6),'INVALID_PHYSICAL_VERSION')
        context,challenge=uuid.uuid4().hex,uuid.uuid4().hex
        new={**p,'context_id':context,'context_version':self.physical_version+1,'context_started_at':now,
             'context_ready':False,'relay_wire_epoch':challenge,'relay_key_confirmation_pending':True}
        new.pop('context_peers',None);new.pop('context_epoch',None)
        sql='UPDATE xj2_binding SET config_json=? WHERE owner_id=? AND workbench_id=? AND account_uid=? AND version=? AND '
        sql+=('BINARY config_json=BINARY ?' if tx.mysql else 'config_json=?')
        out=tx.execute(sql,(json.dumps(new,ensure_ascii=False),self.owner,self.workbench,self.uid,row['version'],row['config_json']))
        require(out.rowcount==1,'BINDING_CHANGED')
        record=dict(operation=OPERATION,target_build=build,binding_version=row['version'],context_sha256=sha(context),
                    challenge_sha256=sha(challenge),source_sha256=source_sha,desktop_sha256=desktop_sha)
        tx.execute('INSERT INTO xj2_audit(audit_id,owner_id,kind,entity_id,created_at,data_json) VALUES(?,?,?,?,?,?)',
                   (uuid.uuid4().hex,self.owner,AUDIT_KIND,OPERATION,now,json.dumps(record)))
        tx.execute('UPDATE xj2_owner SET projection_version=projection_version+1 WHERE owner_id=?',(self.owner,))
        return 'WAITING_FOR_COLLECTOR'

    def check_journals(self, state, prefs):
        institution=prefs['relay_institution_id']
        require(re.fullmatch('[0-9a-f]{32}',institution),'INVALID_INSTITUTION')
        root=state/'institution-path-v1'/institution/'accounts'
        identity=[self.owner,self.workbench,self.uid]
        scope='xunjia:'+wire_digest(identity)
        oldname=sha(json.dumps(identity+[prefs['context_id'],prefs['relay_wire_epoch']]))+'.db'
        require(root.resolve()==root and root.is_dir() and (root/oldname).is_file(),'ORIGINAL_JOURNAL_NOT_PROVEN')
        files=list(root.glob('*.db'))
        require(len(files)<=2048,'JOURNAL_REVIEW_REQUIRED')
        queries=(
            "SELECT COUNT(*) FROM tx_outbox WHERE scope=? AND lower(status) IN ('pending','unknown','queued')",
            "SELECT COUNT(*) FROM fg_upload WHERE scope=? AND state IN ('UPLOADING','UNKNOWN')",
            "SELECT COUNT(*) FROM fg_download WHERE scope=? AND state IN ('RECEIVING','UNKNOWN','STORED','QUARANTINED')",
            "SELECT COUNT(*) FROM ip_delivery WHERE scope=? AND acked=0 AND kind<>'manifest'",
            "SELECT COUNT(*) FROM tx_message WHERE scope=? AND acked=0 AND kind<>'manifest'",
            "SELECT COUNT(*) FROM tx_publication WHERE scope=? AND uploaded=0 AND COALESCE(json_extract(data,'$.kind'),'')<>'manifest'",
        )
        for path in files:
            st=path.lstat()
            require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and path.resolve()==path,'JOURNAL_PATH_UNSAFE')
            for ext in ('-wal','-journal'):
                side=Path(str(path)+ext)
                require(not side.is_symlink() and (not side.exists() or side.stat().st_size==0),'UNVERIFIED_SQLITE_WAL')
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
                matches=db.execute('SELECT COUNT(*) FROM fg_identity WHERE scope=?',(scope,)).fetchone()[0]
                require(path.name!=oldname or matches==1,'ORIGINAL_JOURNAL_SCOPE_MISMATCH')
                if matches:
                    require(not any(db.execute(stmt,(scope,)).fetchone()[0] for stmt in queries),
                            'SERVICE_TRANSPORT_NEEDS_RECONCILIATION')

    def has_accepted_echo(self, state, p):
        institution=p['relay_institution_id']
        require(re.fullmatch('[0-9a-f]{32}',institution),'INVALID_INSTITUTION')
        identity=[self.owner,self.workbench,self.uid]
        name=sha(json.dumps(identity+[p['context_id'],p['relay_wire_epoch']]))+'.db'
        path=state/'institution-path-v1'/institution/'accounts'/name
        if not path.is_file():return False
        require(path.resolve()==path and path.stat().st_nlink==1,'JOURNAL_PATH_UNSAFE')
        # The normal receiver authenticates each manifest before recording the successful acknowledgement.
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
            db.execute('PRAGMA query_only=ON')
            return db.execute("""SELECT 1 FROM tx_message m JOIN tx_source s ON
                s.scope=m.scope AND s.kind=m.kind AND s.id=m.id
                WHERE m.scope=? AND m.kind='manifest' AND m.acked=1 AND s.acked=1 AND COALESCE(s.reason,'')=''
                  AND json_extract(m.data,'$.payload.op')='context_ready'
                  AND json_extract(m.data,'$.payload.contract')=?
                  AND json_extract(m.data,'$.payload.context_id')=?
                  AND json_extract(m.data,'$.payload.context_version')=?
                  AND json_extract(m.data,'$.payload.renewal_challenge')=? LIMIT 1""",
                ('xunjia:'+wire_digest(identity),CONTRACT,p['context_id'],p['context_version'],p['relay_wire_epoch'])).fetchone() is not None
