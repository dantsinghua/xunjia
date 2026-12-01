"""Account-isolated path transport; V2.2 execution and UNKNOWN semantics retained."""
from __future__ import annotations
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from relay.file_gateway import FileGatewayClient, FileGatewayError, GatewayAuth
from relay.file_gateway_connection import connection_client, resolve_tls_files, TLS_FIELDS
from relay.gateway_paths import CONTRACT, InstitutionKeys, account_paths, HISTORY_SECONDS
from relay.institution_codec import InstitutionCodec, retarget
from relay.protocol import Codec, EnvelopeNotReady, EnvelopeRejected, ProtocolError, canonical, digest, envelope, result, token
from .file_gateway_transport import FileGatewayTransport, require_collector_ready
from .receiver_ledger import ContextShapeError, replica_locked, ReplicaExpired

class InstitutionTransport(FileGatewayTransport):
    def __init__(self, binding, inbound, outbound, path, *, role, institution_owner, clock=time.time, channel=None):
        self.channel=binding.channel if channel is None else channel
        if self.channel != binding.channel:raise ProtocolError("PATH_CHANNEL_BINDING_MISMATCH")
        super().__init__(binding, inbound, outbound, path, role=role, clock=clock)
        self.institution_owner = institution_owner
        if role == "service":
            self.codec = InstitutionCodec(binding, institution_owner, clock=clock)
        self.store.codec = self.codec
        self.incoming_kinds = self.incoming_kinds | {"manifest"}
        self.outgoing_kinds = self.outgoing_kinds | {"manifest"}
        self.background_errors = {}
        self.online_guard = None
        self.manifest_handler = None
        self.active_guard = None
        self.context_id = None
        self.context_version = 0
        self.context_ready = False
        self.catalog_provider = None
        self.contacts_provider = None
        with self.store.db() as db:
            db.executescript("CREATE TABLE IF NOT EXISTS ip_delivery(scope TEXT,id TEXT,kind TEXT,fingerprint TEXT,blob BLOB,first_at REAL,last_at REAL,attempts INTEGER,acked INTEGER DEFAULT 0,PRIMARY KEY(scope,id)); CREATE TABLE IF NOT EXISTS ip_ack(scope TEXT,id TEXT,fingerprint TEXT,PRIMARY KEY(scope,id));")

            db.execute("""CREATE TABLE IF NOT EXISTS ip_recovery(
                scope TEXT,id TEXT,fingerprint TEXT,blob_sha256 TEXT,
                file_key TEXT NOT NULL,recovered_at REAL NOT NULL,
                PRIMARY KEY(scope,id,fingerprint,blob_sha256))""")

        self._wire_key_tag=hashlib.sha256(b'institution-wire-v1'+binding.sign_key).hexdigest() if role=='collector' else None
        self._wire_event_floor=self._collector_wire_epoch() if self._wire_key_tag else 0

    def _collector_wire_epoch(self):
        """Retain native event numbering and freeze transport attempts signed with former keys."""
        scope=self.store.scope
        key_tag=self._wire_key_tag
        wire_tables=('tx_packet','tx_publication','tx_outbox','tx_message','tx_source','tx_cursor',
                     'fg_upload','fg_download','ip_delivery','ip_ack','ip_recovery')
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS ip_wire_key(scope TEXT PRIMARY KEY,tag TEXT NOT NULL,event_floor INTEGER NOT NULL)')
            old=db.execute('SELECT tag,event_floor FROM ip_wire_key WHERE scope=?',(scope,)).fetchone()
            if old and old['tag']==key_tag:
                return old['event_floor']
            if old is None:
                # Existing installations have no key tag. Authenticate their stored packet
                # bytes once before treating outstanding old publications as current.
                confirmed=False
                packets=db.execute('SELECT blob FROM tx_packet WHERE scope=? AND length(blob)>0',(scope,))
                for packet in packets:
                    try:self.codec._authenticated(bytes(packet['blob']))
                    except EnvelopeRejected:
                        confirmed=False
                        break
                    confirmed=True
                has_attempts=any(db.execute(f'SELECT 1 FROM {name} WHERE scope=? LIMIT 1',(scope,)).fetchone()
                                 for name in wire_tables)
                rotate=has_attempts and not confirmed
            else:
                rotate=True
            floor=0
            if rotate:
                archived=scope+':retired:'+uuid.uuid4().hex
                for table in wire_tables:
                    db.execute(f'UPDATE {table} SET scope=? WHERE scope=?',(archived,scope))
                # Preserve the native sequence, fingerprints and receipt guard across key changes.
                floor=db.execute('SELECT COALESCE(MAX(seq),0) FROM tx_event WHERE scope=?',(scope,)).fetchone()[0]
                db.execute('UPDATE tx_event_route SET uploaded=2 WHERE scope=? AND uploaded=0',(scope,))
            db.execute('INSERT OR REPLACE INTO ip_wire_key VALUES(?,?,?)',(scope,key_tag,floor))
            return floor

    def _check_wire_key(self):
        if self._wire_key_tag:
            with self.store.db() as db:
                key=db.execute('SELECT tag FROM ip_wire_key WHERE scope=?',(self.store.scope,)).fetchone()
            if not key or key[0]!=self._wire_key_tag:
                raise ProtocolError('INSTITUTION_WIRE_KEY_CHANGED')

    def queue_event(self,event,*,routes=None,control=None):
        self._check_wire_key()
        if self._wire_event_floor:
            with self.store.db() as db:
                old=db.execute('SELECT seq FROM tx_event WHERE scope=? AND id=? AND seq<=?',
                               (self.store.scope,event.get('event_id'),self._wire_event_floor)).fetchone()
            if old:
                # A crash may re-deliver a pre-rotation native event to this host. Prove
                # its identity and return its original sequence without re-uploading.
                return self.store.event(event,control)['source_seq']
        return super().queue_event(event,routes=routes,control=control)

    @classmethod
    def from_institution_config(cls, binding, config, path, *, role, config_dir, channel=None):
        allowed = {"contract","base_url","auth_file","hostname","addresses",*TLS_FIELDS}
        if set(config) - allowed or config.get("contract") != CONTRACT:
            raise FileGatewayError("FILE_GATEWAY_CONFIG_INVALID")
        auth_path = Path(config["auth_file"])
        if not auth_path.is_absolute(): auth_path = Path(config_dir) / auth_path
        auth = GatewayAuth.from_file(auth_path)
        keys = InstitutionKeys.from_auth(auth)
        if binding.seal_key != keys.seal_key or binding.sign_key != keys.sign_key:
            raise FileGatewayError("FILE_GATEWAY_INSTITUTION_KEYS_MISMATCH")
        config = resolve_tls_files(config, config_dir)
        channel=binding.channel if channel is None else channel
        paths = account_paths(binding.workbench_id, binding.account_uid, channel=channel)
        up = connection_client(config, auth, path=paths["uplink_path"])
        down = connection_client(config, auth, path=paths["downlink_path"])
        return cls(binding, up if role == "service" else down, down if role == "service" else up, path, role=role, institution_owner=keys.owner_id, channel=channel)

    def _require_ready(self):
        self._check_wire_key()
        require_collector_ready(self.readiness_guard)

    def _fingerprint(self, data):
        wire = retarget(data, self.institution_owner)
        return digest({k:v for k,v in wire.items() if k not in ("created_at","expires_at","transport_replay")})

    def _safe_retry(self, data):
        return data["kind"] in ("event","receipt") or (data["kind"] == "manifest" and data["payload"].get("op") != "data_ack")

    @replica_locked
    def _publish(self, data, blob):
        self._check_wire_key()
        require_collector_ready(self.publication_guard)
        if data["kind"] in ("receipt", "session_reset_ack") or (
                data["kind"] == "manifest" and data["payload"].get("op") == "data_ack"):
            self._require_ready()
        if self.store.body_expired(data):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
        if not self._safe_retry(data):
            return super()._publish(data, blob)
        fp = self._fingerprint(data)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT fingerprint,acked FROM ip_delivery WHERE scope=? AND id=?", (self.store.scope,data["message_id"])).fetchone()
            if old and old["fingerprint"] != fp: raise ProtocolError("PATH_DELIVERY_ID_CONFLICT")
            if old and old["acked"]: return
            db.execute("INSERT OR IGNORE INTO ip_delivery(scope,id,kind,fingerprint,blob,first_at,last_at,attempts) VALUES(?,?,?,?,?,?,?,0)", (self.store.scope,data["message_id"],data["kind"],fp,blob,self.clock(),0))
            if self._replicas.has_policy(db):
                stored=db.execute('SELECT rowid,blob FROM ip_delivery WHERE scope=? AND id=?',
                                  (self.store.scope,data['message_id'])).fetchone()
                verified=self.codec._authenticated(bytes(stored['blob']))
                self.codec._validate(verified, allow_expired=True)
                self._replicas.record(db,'ip_delivery',stored['rowid'],stored['blob'],self._replicas.source(verified))
        # Recovery is separate evidence, never a rewrite of the original UNKNOWN.
        # The normal route/publication flusher owns advancement after this return.
        with self.store.db() as db:
            recovered = db.execute(
                "SELECT 1 FROM ip_recovery WHERE scope=? AND id=? AND fingerprint=? AND blob_sha256=?",
                (self.store.scope,data["message_id"],fp,hashlib.sha256(blob).hexdigest())).fetchone()
        if recovered:
            return
        return super()._publish(data,blob)

    def _upload_attempted(self, data, blob):
        if not self._safe_retry(data):
            return
        with self.store.db() as db:
            db.execute("UPDATE ip_delivery SET last_at=?,attempts=attempts+1 WHERE scope=? AND id=?",
                       (self.clock(),self.store.scope,data["message_id"]))

    def _queue_ack(self, data, db=None):
        self._require_ready()
        if not self._safe_retry(data): return
        if db is None:
            with self.store.db() as connection:
                return self._queue_ack(data, connection)
        if self.store.body_expired(data, db):return
        db.execute("INSERT INTO ip_ack VALUES(?,?,?) ON CONFLICT(scope,id) DO UPDATE SET fingerprint=excluded.fingerprint",(self.store.scope,data["message_id"],self._fingerprint(data)))

    def ack(self, source_token, *, reason="", db=None):
        self._require_ready()
        if db is None:
            with self.store.db() as connection:
                connection.execute("BEGIN IMMEDIATE")
                return self.ack(source_token, reason=reason, db=connection)
        row = db.execute("SELECT m.data FROM tx_source s JOIN tx_message m ON m.scope=s.scope AND m.kind=s.kind AND m.id=s.id WHERE s.scope=? AND s.token=?",(self.store.scope,source_token)).fetchone()
        if row: self._queue_ack(json.loads(row["data"]), db)
        # Consumption, rejection evidence and reliable delivery ACK share one commit.
        self._require_ready()
        self.store.ack(source_token, db=db, reason=reason)
        self._require_ready()

    @replica_locked
    def _stage_downloads(self):
        self._require_ready()
        with self.store.db() as db:
            fresh = db.execute("SELECT blob FROM fg_download WHERE scope=? AND state=?", (self.store.scope, "STORED")).fetchall()
        super()._stage_downloads()
        # Only a newly downloaded duplicate re-acks; idle polls publish nothing.
        for row in fresh:
            try:
                if not row['blob'] or self.store.blob_expired(row['blob']):continue
                data = self.codec.unpack(bytes(row["blob"]))
            except (EnvelopeRejected, EnvelopeNotReady):
                continue
            with self.store.db() as db:
                saved = db.execute("SELECT acked,data FROM tx_message WHERE scope=? AND kind=? AND id=?", (self.store.scope,data["kind"],data["message_id"])).fetchone()
            if (saved and saved["acked"] and self._safe_retry(data)
                    and self._fingerprint(json.loads(saved["data"])) == self._fingerprint(data)):
                self._queue_ack(data)

    def _poll_pending(self, limit, control_intake):
        self._require_ready()
        # Staging authenticates the bytes, but a manifest may expire while a
        # handler is unavailable. Only retire this control; commands still use
        # the Bridge's existing expiry and native-outcome settlement path.
        self._admit([row for row in self.store.pending(self.stream) if row["kind"] == "manifest"])
        return super()._poll_pending(limit, control_intake)

    @replica_locked
    def publish_manifest(self, payload, *, message_id=None, retained_media_refs=()):
        self._check_wire_key()
        if not isinstance(payload,dict) or payload.get("contract") != CONTRACT: raise ProtocolError("PATH_MANIFEST_CONTRACT_REQUIRED")
        if message_id is None and payload.get("op") in ("activate_context","context_ready"):
            message_id = "ip-context-" + digest(payload)
        now = self.clock()
        data = envelope(self.binding,"manifest",payload,message_id=message_id or "ip-"+uuid.uuid4().hex,created_at=now,expires_at=now+HISTORY_SECONDS)
        with self.store.db() as db:
            restoring=self.store.media_restore_needed(db,data['message_id'],data)
        blob = self.store.packet(data["message_id"],data,self.codec,retained_media_refs=retained_media_refs)
        if restoring:return data['message_id']
        self._publish(data,blob)
        return data["message_id"]

    def _flush_acks(self):
        self._require_ready()
        with self.store.db() as db: rows = db.execute("SELECT id,fingerprint FROM ip_ack WHERE scope=? LIMIT 100",(self.store.scope,)).fetchall()
        if not rows:return
        payload = {"contract":CONTRACT,"op":"data_ack","items":[dict(row) for row in rows]}
        self.publish_manifest(payload)
        self._require_ready()
        with self.store.db() as db:
            db.executemany("DELETE FROM ip_ack WHERE scope=? AND id=? AND fingerprint=?",[(self.store.scope,r["id"],r["fingerprint"]) for r in rows])

    def _reject_ack(self, source_token):
        # Keep the original ciphertext and a deterministic rejection reason.
        # Quarantine, reason, source ACK and cursor advancement either all
        # commit together or all roll back; never confirm any ip_delivery.
        self._require_ready()
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            source = db.execute("SELECT kind,id,stream FROM tx_source WHERE scope=? AND token=?",
                                (self.store.scope,source_token)).fetchone()
            if source is None or source["kind"] != "manifest" or source["stream"] != self.stream:
                raise ProtocolError("PATH_ACK_SOURCE_INVALID")
            db.execute("""UPDATE fg_download SET state='QUARANTINED',code='PATH_ACK_INVALID'
                WHERE scope=? AND seq IN (SELECT position FROM tx_source
                    WHERE scope=? AND stream=? AND kind=? AND id=?)""",
                (self.store.scope,self.store.scope,self.stream,source["kind"],source["id"]))
            self.ack(source_token, reason="PATH_ACK_INVALID", db=db)
            self._require_ready()

    def _accept_ack(self, payload):
        self._require_ready()
        items = payload.get("items")
        if not isinstance(items,list) or len(items)>100:raise ProtocolError("PATH_ACK_INVALID")
        for item in items:
            if not isinstance(item,dict):raise ProtocolError("PATH_ACK_INVALID")
            try:
                token(item.get("id"))
            except ProtocolError:
                raise ProtocolError("PATH_ACK_INVALID") from None
            if not isinstance(item.get("fingerprint"),str) or not re.fullmatch(r"[a-f0-9]{64}",item["fingerprint"]):
                raise ProtocolError("PATH_ACK_INVALID")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                self._require_ready()
                db.execute("UPDATE ip_delivery SET acked=1 WHERE scope=? AND id=? AND fingerprint=?",(self.store.scope,item["id"],item["fingerprint"]))
            self._require_ready()

    @replica_locked
    def retry_data(self, limit=4):
        self._require_ready()
        if type(limit) is not int or not 1 <= limit <= 4:
            raise ValueError("Invalid immutable-data retry limit")
        with self.store.db() as db:
            live='1'
            if self._replicas.has_policy(db):
                # Apply the existing authenticated eligibility check before the
                # batch bound, without advancing an expired row's retry clock.
                db.create_function('replica_retry_live',1,lambda blob: not self.store.blob_expired(blob,db))
                live='replica_retry_live(blob)'
            rows = db.execute(f"SELECT * FROM ip_delivery WHERE scope=? AND acked=0 AND blob IS NOT NULL AND first_at>? AND last_at<? AND {live} ORDER BY last_at LIMIT ?",(self.store.scope,self.clock()-HISTORY_SECONDS,self.clock()-30,limit)).fetchall()
        # A paused consumer must not receive an unbounded stream of duplicate
        # files. Retry immutable data only after the existing FIFO has drained.
        if not rows or self.outbound.pending() > 0:return
        for row in rows:
            self._require_ready()
            if not row['blob'] or self.store.blob_expired(row['blob']):continue
            blob = bytes(row["blob"])
            data = self.codec.unpack(blob)
            if not self._safe_retry(data):continue
            fp = self._fingerprint(data)
            if data["message_id"] != row["id"] or fp != row["fingerprint"]:
                raise ProtocolError("PATH_DELIVERY_ID_CONFLICT")
            identity = hashlib.sha256(blob).hexdigest()
            self._upload_attempted(data, blob)
            uploaded = self.outbound.upload("xj-data-"+identity[:32]+".bin",blob)
            with self.store.db() as db:
                db.execute("""INSERT INTO ip_recovery VALUES(?,?,?,?,?,?)
                    ON CONFLICT(scope,id,fingerprint,blob_sha256) DO UPDATE SET
                    file_key=excluded.file_key,recovered_at=excluded.recovered_at""",
                    (self.store.scope,row["id"],fp,identity,uploaded["file_key"],self.clock()))
            self.last_upload_at = self.clock()
            self._require_ready()

    def poll(self, limit=50, *, control_intake=False, allow_pending_intake=False):
        self._require_ready()
        rows = super().poll(limit=limit,control_intake=control_intake,allow_pending_intake=allow_pending_intake)
        self._require_ready()
        business = []
        for row in rows:
            self._require_ready()
            data = row["envelope"]
            if data["kind"] != "manifest":
                business.append(row); continue
            payload = data["payload"]
            self.codec._validate(data)
            try:
                if payload.get("contract") != CONTRACT:raise ProtocolError("PATH_MANIFEST_VERSION_UNSUPPORTED")
                if payload.get("op") == "data_ack":self._accept_ack(payload)
                elif self.manifest_handler is not None:
                    self._require_ready()
                    self.manifest_handler(data)
                else:raise ProtocolError("PATH_MANIFEST_HANDLER_UNAVAILABLE")
            except ProtocolError as exc:
                # Only proven terminal business outcomes retire a manifest. In
                # particular CONTEXT_VERSION_INVALID can be a future clock value.
                if not isinstance(exc, ContextShapeError) and str(exc) not in {"CONTEXT_SUPERSEDED", "PATH_ACK_INVALID"}:
                    raise
                if str(exc) == "PATH_ACK_INVALID":
                    self._reject_ack(row["source_token"])
                else:
                    self.ack(row["source_token"], reason=str(exc))
                continue
            self.ack(row["source_token"])
        for name,operation in (("data_ack",self._flush_acks),("data_retry",self.retry_data)):
            self._require_ready()
            try:
                operation();self.background_errors.pop(name,None)
            except (OSError,FileGatewayError) as exc:
                self.background_errors[name]={"code":getattr(exc,"code",type(exc).__name__),"status":getattr(exc,"status",None),"at":self.clock()}
        return business

    def delivery_diagnostics(self):
        return {**super().delivery_diagnostics(),"background_errors":dict(self.background_errors)}

    def send(self, command):
        if self.role=="service" and self.active_guard is not None and not self.active_guard(command):
            return result(command,"failed","account-context-changed-before-submission")
        if self.role=="service" and (self.online_guard is None or not self.online_guard()):
            return result(command,"failed","collector-offline-before-submission")
        if self.channel == "qidian" and str(command.get("peer_id","")).startswith("g_"):
            return result(command,"failed","group-auto-reply-not-supported")
        return super().send(command)

    def catalog(self):
        return self.catalog_provider() if self.catalog_provider else super().catalog()

    def contacts(self):
        return self.contacts_provider() if self.contacts_provider else super().contacts()
