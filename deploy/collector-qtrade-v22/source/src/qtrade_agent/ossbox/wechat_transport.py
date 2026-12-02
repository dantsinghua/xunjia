"""Collector-local transport controls for the two WeChat publication routes."""
import hashlib
from contextvars import ContextVar
from contextlib import contextmanager, nullcontext

from relay.gateway_paths import HISTORY_SECONDS
from relay.protocol import ProtocolError
from server.institution_transport import InstitutionTransport
from server.wechat_capture_transport import CaptureTransport
from server.receiver_ledger import replica_locked
from ..wechat_uplink import WechatUplinkPaused


class WechatAccountTransport(InstitutionTransport):
    def __init__(self, *args, gate, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = gate

    def flush_events(self, limit=50):
        if not 1 <= limit <= 200:
            raise ValueError("Invalid event publication limit")
        if not self.gate.enabled():
            return 0
        try:
            return super().flush_events(limit)
        except WechatUplinkPaused:
            # The SDK sets uploaded only after _publish_event returns.
            return 0

    def _publish_event(self, data, blob):
        with self.gate.publication() as enabled:
            if not enabled:
                raise WechatUplinkPaused()
            return super()._publish_event(data, blob)

    def publish_manifest(self, payload, **kwargs):
        if payload.get("op") not in ("native_media", "media_chunk"):
            return super().publish_manifest(payload, **kwargs)
        with self.gate.publication() as enabled:
            if not enabled:
                raise WechatUplinkPaused()
            return super().publish_manifest(payload, **kwargs)

    def retry_data(self, limit=4):
        # The peer retry loop writes immutable packets directly to outbound.
        with self.gate.publication() as enabled:
            if enabled:
                return super().retry_data(limit)
            return self._retry_controls(limit)

    @replica_locked
    def _retry_controls(self, limit):
        self._require_ready()
        if type(limit) is not int or not 1 <= limit <= 4:
            raise ValueError("Invalid immutable-data retry limit")
        with self.store.db() as db:
            live = "1"
            if self._replicas.has_policy(db):
                db.create_function("replica_retry_live", 1, lambda blob: not self.store.blob_expired(blob, db))
                live = "replica_retry_live(blob)"
            rows = db.execute(
                "SELECT * FROM ip_delivery WHERE scope=? AND acked=0 AND blob IS NOT NULL "
                "AND (kind='receipt' OR (kind='manifest' AND id GLOB 'ip-context-*')) "
                "AND first_at>? AND last_at<? " f"AND {live} " "ORDER BY last_at LIMIT ?",
                (self.store.scope, self.clock() - HISTORY_SECONDS, self.clock() - 30, limit),
            ).fetchall()
        if not rows or self.outbound.pending() > 0:
            return
        for row in rows:
            self._require_ready()
            blob = bytes(row["blob"])
            if self.store.blob_expired(blob):
                continue
            data = self.codec.unpack(blob)
            if data["kind"] != "receipt" and not (
                    data["kind"] == "manifest" and data["payload"].get("op") == "context_ready"):
                continue
            fp = self._fingerprint(data)
            if data["message_id"] != row["id"] or fp != row["fingerprint"]:
                raise ProtocolError("PATH_DELIVERY_ID_CONFLICT")
            identity = hashlib.sha256(blob).hexdigest()
            self._upload_attempted(data, blob)
            uploaded = self.outbound.upload("xj-data-" + identity[:32] + ".bin", blob)
            with self.store.db() as db:
                db.execute(
                    "INSERT INTO ip_recovery VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(scope,id,fingerprint,blob_sha256) DO UPDATE SET "
                    "file_key=excluded.file_key,recovered_at=excluded.recovered_at",
                    (self.store.scope, row["id"], fp, identity, uploaded["file_key"], self.clock()),
                )
            self.last_upload_at = self.clock()
            self._require_ready()


class WechatCaptureTransport(CaptureTransport):
    def __init__(self, *args, resolve_gate, **kwargs):
        super().__init__(*args, **kwargs)
        self.resolve_gate = resolve_gate
        self._admitted = ContextVar("capture_message_gate", default=None)

    @contextmanager
    def _publication(self):
        gate = self.resolve_gate()
        with gate.publication() if gate is not None else nullcontext(False) as enabled:
            token = self._admitted.set((gate, enabled))
            try:
                yield enabled
            finally:
                self._admitted.reset(token)

    def publish_manifest(self, payload, **kwargs):
        if payload.get("op") in ("capture_hello", "data_ack"):
            return super().publish_manifest(payload, **kwargs)
        with self._publication() as enabled:
            if not enabled:
                raise WechatUplinkPaused()
            return super().publish_manifest(payload, **kwargs)

    def retry_data(self, limit=4):
        # Pin the selected local account throughout the peer retry scan.
        # A grant can survive a login/slot change.
        with self._publication():
            return super().retry_data(limit)

    def _permitted(self, data):
        if not super()._permitted(data):
            return False
        if data["payload"].get("op") in ("capture_hello", "data_ack"):
            return True
        gate = self.resolve_gate()
        admission = self._admitted.get()
        return gate is not None and admission == (gate, True)
