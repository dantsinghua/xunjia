"""Service-only decoded input archive for thirty-day download-cache retention."""
from __future__ import annotations
import json
import math
import re
import time

from relay.institution_directory import InstitutionDirectory as BaseInstitutionDirectory
from relay.gateway_paths import CONTRACT, ORGANIZATION_PATH
from relay.protocol import ProtocolError, canonical, digest, token
from .retention_cursor import ensure_singleton_cursor, singleton_page


class InstitutionDirectory(BaseInstitutionDirectory):
    def __init__(self, path, keys, *, clock=time.time):
        super().__init__(path,keys,clock=clock)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS ip_input_data(seq INTEGER PRIMARY KEY,body TEXT NOT NULL)")

            db.execute("""
                CREATE TABLE IF NOT EXISTS ip_org_order(
                    slot TEXT PRIMARY KEY, source TEXT NOT NULL, stamp REAL NOT NULL,
                    revision INTEGER NOT NULL, fingerprint TEXT NOT NULL)
            """)

            error = db.execute("SELECT code FROM ip_directory_error WHERE kind='organization'").fetchone()
            if error and not db.execute("SELECT 1 FROM ip_org_order LIMIT 1").fetchone():
                self._restore_legacy_order(db, error["code"])

    def _restore_legacy_order(self, db, error_code):
        snapshot = db.execute("""
            SELECT fingerprint, stamp FROM ip_snapshot
            WHERE kind='organization' AND workbench='institution' AND account='organization'
        """).fetchone()
        # LEFT JOIN deliberately preserves a missing archive on the last applied
        # input. An older error cannot establish the identity of that last input.
        rows = db.execute("""
            SELECT d.body FROM ip_input i LEFT JOIN ip_input_data d ON d.seq=i.seq
            WHERE i.path=? AND i.state='APPLIED' ORDER BY i.seq DESC
        """, (ORGANIZATION_PATH,))
        restored_result = False
        for index, row in enumerate(rows):
            try:
                message = json.loads(row["body"])
                payload = message["payload"]
                if (message.get("owner_user_id") != self.keys.owner_id or message.get("kind") != "manifest"
                        or message.get("account_uid") != "organization" or payload.get("op") != "organization"
                        or payload.get("contract") != CONTRACT):
                    raise ValueError
                source = token(message["workbench_id"])
                stamp, revision = payload["updated_at"], payload["revision"]
                if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                        or type(revision) is not int or not 1 <= revision <= 2**63 - 1):
                    raise ValueError
                fingerprint = digest(payload)
            except (ValueError, TypeError, AttributeError, KeyError, ProtocolError):
                if index == 0:
                    break
                continue
            if index == 0:
                if (payload.get("state") in ("ready", "empty")
                        or self._error_code(payload) != error_code
                        or snapshot and stamp < snapshot["stamp"]):
                    break
                slot = "result"
                restored_result = True
            elif snapshot and fingerprint == snapshot["fingerprint"]:
                slot = "success"
            else:
                continue
            db.execute("INSERT INTO ip_org_order VALUES(?,?,?,?,?)",
                       (slot, source, stamp, revision, fingerprint))
            if slot == "success" or snapshot is None:
                break
        if not restored_result:
            # A durable marker avoids retrying an ambiguous historical inference.
            # Only the 'success' and 'result' slots participate in ordering.
            db.execute("INSERT INTO ip_org_order VALUES('legacy_checked','',0,0,'')")

    @staticmethod
    def _error_code(payload):
        code = payload.get("error_code")
        if isinstance(code, str) and re.fullmatch(r"ORG_[A-Z0-9_]{1,75}", code):
            return code
        return "ORGANIZATION_REFRESH_FAILED"

    @staticmethod
    def _advances(old, source, stamp, revision, fingerprint):
        if old is None:
            return True
        if stamp != old["stamp"]:
            return stamp > old["stamp"]
        if old["source"] == source and revision != old["revision"]:
            return revision > old["revision"]
        if fingerprint != old["fingerprint"]:
            raise ProtocolError("DIRECTORY_REVISION_CONFLICT")
        return False

    def put(self, data):
        payload = data["payload"]
        if payload.get("op") != "organization":
            return super().put(data)
        if data.get("owner_user_id") != self.keys.owner_id:
            raise ProtocolError("INSTITUTION_DIRECTORY_OWNER_MISMATCH")
        if payload.get("contract") != CONTRACT:
            raise ProtocolError("DIRECTORY_CONTRACT_UNSUPPORTED")
        source = token(data["workbench_id"])
        if data.get("channel", "qidian") not in ("qidian", "wechat"):
            raise ProtocolError("DIRECTORY_CHANNEL_INVALID")
        if data["kind"] != "manifest" or token(data["account_uid"]) != "organization":
            raise ProtocolError("ORGANIZATION_IDENTITY_INVALID")
        stamp, revision = payload.get("updated_at"), payload.get("revision")
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or stamp > self.clock() + 60 or type(revision) is not int or revision < 1):
            raise ProtocolError("DIRECTORY_REVISION_INVALID")
        success = payload.get("state") in ("ready", "empty")
        if success:
            org = payload.get("org")
            if not isinstance(org, dict) or not all(isinstance(org.get(k), list) for k in ("departments", "members")):
                raise ProtocolError("ORGANIZATION_INVALID")
        fingerprint = digest(payload)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            orders = {row["slot"]: row for row in db.execute("SELECT * FROM ip_org_order")}
            # Older successful rows retain the source time but not the publisher ID.
            previous = orders.get("success")
            if previous is None:
                previous = db.execute("""
                    SELECT NULL AS source,stamp,revision,fingerprint FROM ip_snapshot
                    WHERE kind='organization' AND workbench='institution' AND account='organization'
                """).fetchone()
            latest = self._advances(orders.get("result", previous), source, stamp, revision, fingerprint)
            save_success = success and self._advances(previous, source, stamp, revision, fingerprint)
            if save_success:
                db.execute("""
                    INSERT OR REPLACE INTO ip_snapshot(kind,workbench,account,revision,stamp,body,fingerprint)
                    VALUES('organization','institution','organization',?,?,?,?)
                """, (revision, stamp, canonical(payload).decode(), fingerprint))
            if latest:
                if success:
                    db.execute("DELETE FROM ip_directory_error WHERE kind='organization'")
                else:
                    code = self._error_code(payload)
                    db.execute("INSERT OR REPLACE INTO ip_directory_error VALUES('organization',?,?)",
                               (code, self.clock()))
            for slot, advance in (("success", save_success), ("result", latest)):
                if advance:
                    db.execute("INSERT OR REPLACE INTO ip_org_order VALUES(?,?,?,?,?)",
                               (slot, source, stamp, revision, fingerprint))
            return save_success

    def _apply_input(self, seq, path, value):
        # 严格沿用父类的路径核验和落账顺序；归档直接使用这次已认证的同一个对象。
        super()._apply_input(seq, path, value)
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO ip_input_data VALUES(?,?)",(seq,canonical(value).decode()))

    def archive_old_inputs(self, *, limit=50):
        """Backfill parsed data before expiry; never replay old directory snapshots."""
        if type(limit) is not int or not 1<=limit<=100:raise ValueError("DIRECTORY_ARCHIVE_LIMIT_INVALID")
        with self.db() as db:
            ensure_singleton_cursor(db, 'ip_input_backfill')
            query = """SELECT seq,blob FROM ip_input WHERE state='APPLIED' AND blob IS NOT NULL
                       AND seq>? AND seq<=? AND NOT EXISTS (SELECT 1 FROM ip_input_data d WHERE d.seq=ip_input.seq)
                       ORDER BY seq LIMIT ?"""
            rows = singleton_page(db, 'ip_input_backfill', 'SELECT COALESCE(MAX(seq),0) FROM ip_input', query, limit)
        stored=0
        for row in rows:
            try:value=self._decode(bytes(row["blob"]))
            except (ProtocolError,ValueError,TypeError):continue
            with self.db() as db:
                db.execute("INSERT OR IGNORE INTO ip_input_data VALUES(?,?)",(row["seq"],canonical(value).decode()))
            stored+=1
        return stored
