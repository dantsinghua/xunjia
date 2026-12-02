"""Durable its-relay transport with isolated download failures.
Downloads consume files. Preserve uncertain outcomes for diagnostics without
blocking later files; native receipt and command deduplication remain authoritative.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import time
from relay.file_gateway import FileGatewayClient, FileGatewayError, GatewayAuth, timing_event
from relay.protocol import EnvelopeExpired, EnvelopeNotReady, EnvelopeRejected, ProtocolError, canonical, digest
from .receiver_ledger import account_lock, replica_locked, ReplicaExpired
from .transports import _Transport, TransportUnavailable

UPLINK = frozenset(("event", "receipt", "catalog", "contacts", "session_reset_ack"))
DOWNLINK = frozenset(("command", "cancel", "query", "session_reset"))
# The collector Bridge settles these from durable evidence into a terminal receipt, never executing them.
EXPIRED_SETTLEMENT = frozenset(("command", "cancel", "query"))
# Idempotent, independently ordered data may pass a time-ahead envelope; controls and commands keep file order.
REORDERABLE = frozenset(("event", "receipt"))


class CollectorNotReady(RuntimeError):
    """Pause durable input without converting it to a business rejection."""


def require_collector_ready(guard):
    if guard is None:
        return
    try:
        if guard() is True:
            return
    except Exception:
        pass
    raise CollectorNotReady("COLLECTOR_NOT_READY")


def publication_network_error(exc):
    """Only failures at the file publication boundary permit degraded intake."""
    if not isinstance(exc, FileGatewayError):
        return False
    if exc.code == "FILE_GATEWAY_HTTP_ERROR":
        return type(exc.status) is int and 500 <= exc.status <= 599
    return exc.code in {
        "FILE_UPLOAD_OUTCOME_UNKNOWN", "FILE_GATEWAY_OUTCOME_UNKNOWN",
        "FILE_GATEWAY_UNAVAILABLE", "FILE_TLS_HANDSHAKE_FAILED",
        "FILE_RATE_LIMITED", "FILE_UPLOAD_RESPONSE_INVALID",
        "FILE_GATEWAY_RESPONSE_INVALID", "FILE_GATEWAY_RESPONSE_TRUNCATED",
    }

class FileGatewayTransport(_Transport):
    route = "oss"  # Business route unchanged; only the file carrier changes.
    polls_downlink = True

    def __init__(self, binding, inbound, outbound, path, *, role, allow_shared_test_queue=False, **kwargs):
        if role not in ("service", "collector") or type(allow_shared_test_queue) is not bool:
            raise FileGatewayError("FILE_GATEWAY_ROLE_INVALID")
        if inbound.queue_identity == outbound.queue_identity and not allow_shared_test_queue:
            raise FileGatewayError("FILE_GATEWAY_SEPARATE_QUEUES_REQUIRED")
        self.background_errors = {}
        self.inbound, self.outbound, self.role = inbound, outbound, role
        self.last_upload_at = None
        # Service publications use their own actor fences. A collector must be
        # attached to its live host before publishing native observations or receipts.
        self.readiness_guard = (lambda: False) if role == 'collector' else None
        self.publication_guard = self.readiness_guard
        self.incoming_kinds = UPLINK if role == "service" else DOWNLINK
        self.outgoing_kinds = DOWNLINK if role == "service" else UPLINK
        self.stream = "file-gateway-" + role
        self.allow_shared_test_queue = allow_shared_test_queue
        super().__init__(binding, path, **kwargs)
        self.store.path.chmod(0o600)
        identity = canonical([role, inbound.queue_identity, outbound.queue_identity]).decode()
        with self.store.db() as db:
            db.executescript("CREATE TABLE IF NOT EXISTS fg_identity(scope TEXT PRIMARY KEY,identity TEXT NOT NULL); CREATE TABLE IF NOT EXISTS fg_upload(scope TEXT,id TEXT,state TEXT,file_key TEXT,code TEXT,PRIMARY KEY(scope,id)); CREATE TABLE IF NOT EXISTS fg_download(seq INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT,state TEXT,name TEXT,blob BLOB,code TEXT);")
            columns={r[1] for r in db.execute("PRAGMA table_info(fg_download)")}
            if "received_at" not in columns:db.execute("ALTER TABLE fg_download ADD COLUMN received_at REAL")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT identity FROM fg_identity WHERE scope=?", (self.store.scope,)).fetchone()
            if row and row[0] != identity:
                raise FileGatewayError("FILE_GATEWAY_STATE_ROUTE_CHANGED")
            db.execute("INSERT OR IGNORE INTO fg_identity VALUES(?,?)", (self.store.scope, identity))

    @replica_locked
    def _publish(self, data, blob):
        require_collector_ready(self.publication_guard)
        if data["kind"] in ("receipt", "session_reset_ack"):
            require_collector_ready(self.readiness_guard)
        if self.store.body_expired(data):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
        if data["kind"] not in self.outgoing_kinds:
            raise ProtocolError("FILE_GATEWAY_OUTBOUND_DIRECTION_INVALID")
        identity = hashlib.sha256(blob).hexdigest()
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM fg_upload WHERE scope=? AND id=?", (self.store.scope, identity)).fetchone()
            if row and row[0] == "UPLOADED":
                return
            if row and row[0] in ("UPLOADING", "UNKNOWN"):
                raise FileGatewayError("FILE_UPLOAD_OUTCOME_UNKNOWN", ambiguous=True)
            db.execute("INSERT INTO fg_upload VALUES(?,?,?,?,?) ON CONFLICT(scope,id) DO UPDATE SET state=excluded.state,code=excluded.code", (self.store.scope, identity, "UPLOADING", "", ""))
        self._upload_attempted(data, blob)
        started = time.monotonic()
        timing_event('upload_started', role=self.role, blob_sha256=identity)
        try:
            result = self.outbound.upload("xunjia-v22-" + data["kind"] + "-" + identity[:32] + ".bin", blob)
        except Exception as exc:
            ambiguous = not isinstance(exc, FileGatewayError) or exc.ambiguous
            code = exc.code if isinstance(exc, FileGatewayError) else "FILE_UPLOAD_OUTCOME_UNKNOWN"
            with self.store.db() as db:
                db.execute("UPDATE fg_upload SET state=?,code=? WHERE scope=? AND id=?", ("UNKNOWN" if ambiguous else "REJECTED", code, self.store.scope, identity))
            timing_event('upload_completed', role=self.role, blob_sha256=identity,
                         elapsed_ms=round((time.monotonic()-started)*1000,3), code=code, ambiguous=ambiguous)
            raise FileGatewayError(code, status=getattr(exc,"status",None), ambiguous=ambiguous) from None
        with self.store.db() as db:
            db.execute("UPDATE fg_upload SET state=?,file_key=?,code=? WHERE scope=? AND id=?", ("UPLOADED", result["file_key"], "", self.store.scope, identity))
        self.last_upload_at = self.clock()
        require_collector_ready(self.publication_guard)
        timing_event('upload_completed', role=self.role, blob_sha256=identity,
                     elapsed_ms=round((time.monotonic()-started)*1000,3), code='UPLOADED', ambiguous=False)

    def _upload_attempted(self, data, blob):
        """Called only after admission of a new network upload attempt."""

    def _publish_event(self, data, blob):
        self._publish(data, blob)

    def receive_ready(self):
        # Historical file outcomes do not disable the account intake.
        return True

    @replica_locked
    def _stage_downloads(self):
        with self.store.db() as db:
            rows = db.execute("SELECT * FROM fg_download WHERE scope=? AND state=? ORDER BY seq", (self.store.scope, "STORED")).fetchall()
        barrier = False
        for row in rows:
            try:
                if not row['blob']:continue
                blob = bytes(row["blob"])
                if self.store.blob_expired(blob):continue
                try:
                    data = self.codec.unpack(blob)
                except EnvelopeExpired:
                    if self.role != "collector":raise
                    data = self.codec._authenticated(blob)
                    if data.get("kind") not in EXPIRED_SETTLEMENT:raise
                    self.codec._validate(data, allow_expired=True)
                if data["kind"] not in self.incoming_kinds:
                    raise EnvelopeRejected("FILE_QUEUE_DIRECTION_MISMATCH")
                if barrier and data["kind"] not in REORDERABLE:continue
                self.store.stage(self.stream, "v1", row["seq"], data, download_blob=blob)
                timing_event('download_staged', role=self.role, download_seq=row['seq'],
                             blob_sha256=hashlib.sha256(blob).hexdigest(),
                             message_ref=hashlib.sha256(data['message_id'].encode()).hexdigest())
            except EnvelopeNotReady:
                # Ahead of the local clock: retried by a later poll; only ordered kinds wait behind it.
                barrier = barrier or self.codec._authenticated(blob).get("kind") not in REORDERABLE
                with self.store.db() as db:
                    db.execute("UPDATE fg_download SET code=? WHERE seq=? AND scope=?", ("ENVELOPE_TIME_AHEAD", row["seq"], self.store.scope))
                continue
            except EnvelopeRejected:
                with self.store.db() as db:
                    db.execute("UPDATE fg_download SET state=?,code=? WHERE seq=? AND scope=?", ("QUARANTINED", "FILE_QUEUE_ENVELOPE_REJECTED", row["seq"], self.store.scope))
                continue
            with self.store.db() as db:
                db.execute("UPDATE fg_download SET state=? WHERE seq=? AND scope=?", ("STAGED", row["seq"], self.store.scope))

    def ack(self, source_token, *, reason="", db=None):
        self.store.ack(source_token, db=db, reason=reason)

    def _admit(self, rows, *, expired_kinds=frozenset()):
        """Revalidate staged rows one by one; a single bad row never blocks the rows behind it."""
        admitted = []
        for row in rows:
            try:
                self.codec._validate(row["envelope"], allow_expired=row["kind"] in expired_kinds)
            except EnvelopeNotReady:
                continue
            except EnvelopeExpired:
                self.ack(row["source_token"], reason="ENVELOPE_EXPIRED")
                continue
            except EnvelopeRejected:
                with self.store.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("""UPDATE fg_download SET state='QUARANTINED',code='FILE_QUEUE_ENVELOPE_REJECTED'
                        WHERE scope=? AND seq IN (SELECT position FROM tx_source WHERE scope=? AND token=?)""",
                               (self.store.scope, self.store.scope, row["source_token"]))
                    self.ack(row["source_token"], reason="FILE_QUEUE_ENVELOPE_REJECTED", db=db)
                continue
            admitted.append(row)
        return admitted

    def _poll_pending(self, limit, control_intake):
        if not control_intake:
            if self.role == "service":
                return self._admit(self.store.pending(self.stream, limit=limit, prioritize_control=True))
            return self._admit(self.store.pending(self.stream)[:limit])
        # These bytes were authenticated before durable staging. The
        # Bridge still rejects an expired command before execution; allow
        # that rejection to retire the old input without hiding a reset.
        return self._admit(self.store.pending(self.stream, limit=limit), expired_kinds=DOWNLINK)

    def _receive_one(self):
        with self.store.db() as db:
            seq = db.execute("INSERT INTO fg_download(scope,state,name,blob,code) VALUES(?,?,?,?,?)", (self.store.scope, "RECEIVING", "", None, "")).lastrowid
        try:
            value = self.inbound.download()
        except Exception as exc:
            ambiguous = not isinstance(exc, FileGatewayError) or exc.ambiguous
            code = exc.code if isinstance(exc, FileGatewayError) else "FILE_DOWNLOAD_OUTCOME_UNKNOWN"
            with self.store.db() as db:
                db.execute("UPDATE fg_download SET state=?,code=? WHERE seq=? AND scope=?", ("UNKNOWN" if ambiguous else "REJECTED", code, seq, self.store.scope))
            raise FileGatewayError(code, status=getattr(exc,"status",None), ambiguous=ambiguous) from None
        with self._replicas.lock():
            content=value.content if value else None
            validation_error=None
            if content:
                try:
                    if self.store.blob_expired(content):content=None
                except (EnvelopeRejected, EnvelopeNotReady):pass
                except Exception as exc:validation_error=exc
            with self.store.db() as db:
                db.execute("UPDATE fg_download SET state=?,name=?,blob=?,received_at=? WHERE seq=? AND scope=?", ("EMPTY" if value is None else "STORED", value.name if value else "", content, self.clock() if value else None, seq, self.store.scope))
            if validation_error is not None:raise validation_error
        if value is not None:
            timing_event('download_stored', role=self.role, download_seq=seq,
                         blob_sha256=hashlib.sha256(value.content).hexdigest())
        return value

    def poll(self, limit=50, *, control_intake=False, allow_pending_intake=False):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Invalid file-gateway poll limit")
        if type(control_intake) is not bool or control_intake and self.role != 'collector':
            raise ValueError('Reset control intake requires the collector role')
        if type(allow_pending_intake) is not bool or allow_pending_intake and self.role != 'service':
            raise ValueError('Pending media intake requires the service role')
        # Separate from the publication lock: the native guard only reads local state.
        with account_lock(str(self.store.path) + ".download", self.binding):
            self._stage_downloads()
            pending = self._poll_pending(limit, control_intake)
            if pending and not control_intake and not allow_pending_intake:
                return pending
            if self.role == "service" and limit >= 8:
                available=self.inbound.pending()
                if available >= 8:
                    # One consumer holds the account download lock. Each bounded
                    # HTTP request commits its RECEIVING/STORED outcome separately;
                    # an interrupted batch is recovered from the same local journal.
                    with ThreadPoolExecutor(max_workers=8) as pool:
                        futures=[pool.submit(self._receive_one) for _ in range(min(limit,available))]
                        for future in futures:future.result()
                    self._stage_downloads()
                    return self._poll_pending(limit, control_intake)
            for _ in range(limit):
                value = self._receive_one()
                if value is None:
                    break
                self._stage_downloads()
            return self._poll_pending(limit, control_intake)

    def receive_only(self, limit=50):
        """Persist downloaded bytes without business staging, execution or ACK."""
        if type(limit) is not int or not 1 <= limit <= 200 or self.role != 'collector':
            raise ValueError('Invalid receive-only intake')
        received=0
        with account_lock(str(self.store.path) + '.download', self.binding):
            for _ in range(limit):
                if self._receive_one() is None:
                    break
                received+=1
        return received

    def reconcile(self, command):
        self._command(command, "query")
        self.poll(allow_pending_intake=self.role == "service")
        receipt = self.store.receipt(command)
        if receipt and receipt["status"] in ("sent", "failed", "cancelled"):
            return receipt
        self._submit(command, "query")
        return receipt or self._waiting(command)

    def _book(self, kind):
        self.poll()
        with self.store.db() as db:
            row = db.execute("SELECT data FROM tx_message WHERE scope=? AND kind=? ORDER BY rowid DESC LIMIT 1", (self.store.scope, kind)).fetchone()
        if row is None:
            raise TransportUnavailable("NOT_CONFIGURED: FILE_GATEWAY_DIRECTORY")
        value = json.loads(row[0])
        if self.store.body_expired(value):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
        self.codec._validate(value)
        return value["payload"]

    def catalog(self):
        return self._book("catalog")

    def contacts(self):
        return self._book("contacts")

    def delivery_diagnostics(self):
        with self.store.db() as db:
            downloads = db.execute("SELECT seq,state,code FROM fg_download WHERE scope=? AND (state IN (?,?,?) OR state=? AND code=?) ORDER BY seq LIMIT 50", (self.store.scope, "RECEIVING", "UNKNOWN", "QUARANTINED", "STORED", "ENVELOPE_TIME_AHEAD")).fetchall()
            uploads = db.execute("SELECT id,state,code FROM fg_upload WHERE scope=? AND state IN (?,?) LIMIT 50", (self.store.scope, "UPLOADING", "UNKNOWN")).fetchall()
        return {"carrier": "its-relay", "role": self.role, "independent_queues": self.inbound.queue_identity != self.outbound.queue_identity, "download_replay_supported": False, "download_blockers": [], "download_issues": [dict(r) for r in downloads], "upload_unknown": [dict(r) for r in uploads]}
