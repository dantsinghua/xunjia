"""Verified local institution-host ownership; no credentials or service startup."""
from __future__ import annotations
import hashlib
import json
import math
import os
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from relay.protocol import ProtocolError, digest, token
from server.receiver_ledger import ReplicaIdentity, account_lock
from server.transports import register_retained_deadlines, register_retained_media_refs, scrub_retained_replicas
from ..retention import DAY_MS, effective_message_days, shared_deadline_seconds, retention_upper_cap
from .capture import _capture_path_identity
from .host_retention_cleanup import RetainedReplicaCleanup

HOST_OWNER_PREFIX = "institution.retained_owner."
HOST_FILES = ("host.sqlite3", "publication.sqlite3", "receiver.sqlite3")

_INSERT_OWNER = "INSERT OR IGNORE INTO settings(key,value_json,updated_ms,updated_by) VALUES(?,?,?,?)"


@contextmanager
def _owner_registration(store, key):
    with store._tx() as db:
        row = db.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        yield db, row


def _cleanup_owners(entries, now_ms, limit, resolve, sqlite_error):
    counts = dict(scrubbed=0, deferred=0, unverified=0)
    for entry in entries:
        remaining = limit - counts["scrubbed"]
        if remaining <= 0:
            counts["deferred"] += 1
            break
        try:
            owner = resolve(entry)
            result = owner.cleanup(now_ms, min(remaining, 200))
            for key in counts:
                counts[key] += result[key]
        except (OSError, ValueError, KeyError, TypeError, sqlite_error()):
            counts["unverified"] += 1
    return counts


def _retention_page(db, cursor_query, select, size, *, wrap=""):
    saved = db.execute(cursor_query).fetchone()
    cursor = int(saved[0]) if saved else 0
    rows = db.execute(select + " WHERE rowid>? ORDER BY rowid LIMIT ?", (cursor, size())).fetchall()
    if not rows and cursor:
        rows = db.execute(select + wrap + " ORDER BY rowid LIMIT ?", (size(),)).fetchall()
    return saved, rows


def _owner_key(relative_root):
    return HOST_OWNER_PREFIX + hashlib.sha256(relative_root.encode()).hexdigest()


def _private_root(root):
    for path, forbidden in ((root, 0o022), *((root / name, 0o077) for name in HOST_FILES)):
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & forbidden:
            raise ProtocolError("HOST_RETENTION_PERMISSIONS_UNSAFE")


@contextmanager
def _host_binding(root):
    db = sqlite3.connect((root / "host.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=5)
    with closing(db):
        yield db.execute("SELECT value FROM host_meta WHERE key='binding'").fetchone()


def probe_host_root(root, binding):
    """Read original evidence before a normal constructor can initialize it."""
    root = Path(os.path.abspath(root))
    proof = {"root": _capture_path_identity(root, directory=True),
             **{name: _capture_path_identity(root / name) for name in HOST_FILES}}
    _private_root(root)
    with _host_binding(root) as row:
        expected = [binding.owner_user_id, binding.account_uid, binding.workbench_id]
        if binding.channel != "qidian":
            expected.append(binding.channel)
        if row is None or json.loads(row[0]) != expected:
            raise ProtocolError("HOST_RETENTION_OWNER_UNVERIFIED")
    return proof


class HostOwner(RetainedReplicaCleanup):
    def __init__(self, store, data_dir, record, *, cleanup_cap=None):
        self.store = store
        self.data_dir = Path(os.path.abspath(data_dir))
        self.record = record
        self.cleanup_cap = cleanup_cap
        self.root = self.data_dir / record["relative_root"]

    @contextmanager
    def lock(self):
        self.validate()
        r = self.record
        identity = ReplicaIdentity(r["owner_user_id"], r["workbench_id"], r["native_uid"], r["channel"])
        with account_lock(self.root / "host.sqlite3", identity):
            self.validate()
            yield

    @contextmanager
    def db(self):
        self.validate()
        db = sqlite3.connect((self.root / "host.sqlite3").as_uri() + "?mode=rw", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        with closing(db), db:
            yield db
            self.validate()

    def prepare(self):
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS host_retention(
                source TEXT PRIMARY KEY,source_ts_ms INTEGER NOT NULL,session_id TEXT,
                deadline_ms INTEGER NOT NULL,retired INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS host_media_ref(
                reference_id TEXT PRIMARY KEY,source TEXT NOT NULL,target_kind TEXT NOT NULL,
                target_id TEXT NOT NULL,media_id INTEGER NOT NULL,first_seen_ms INTEGER NOT NULL,
                ready_ms INTEGER NOT NULL,sha256 TEXT NOT NULL,media_deadline_ms INTEGER NOT NULL,
                retired INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS host_media_ref_sha ON host_media_ref(sha256)")

    def media_generations(self, event):
        rows = []
        for item in event.get("media", []):
            mid = item.get("media_id")
            if type(mid) is not int:
                continue
            row = self.store.con.execute("SELECT id,first_seen_ms,ready_ms,sha256,status FROM media WHERE id=?",
                                         (mid,)).fetchone()
            if row:
                rows.append(dict(row))
        return rows

    def media_refs(self, db, *, source=None, sha=None):
        # Include every reference and every generation, not just this cleanup page.
        query = """SELECT m.*,r.deadline_ms AS source_deadline,r.retired AS source_retired,
            (SELECT MIN(g.media_deadline_ms) FROM host_media_ref g WHERE g.media_id=m.media_id
              AND g.first_seen_ms=m.first_seen_ms AND g.ready_ms=m.ready_ms AND g.sha256=m.sha256) AS generation_deadline
            FROM host_media_ref m JOIN host_retention r ON r.source=m.source"""
        clauses, args = [], []
        if source is not None:
            clauses.append("m.source=?"); args.append(source)
        if sha is not None:
            clauses.append("m.sha256=?"); args.append(sha)
        return db.execute(query + (" WHERE " + " AND ".join(clauses) if clauses else "") +
                          " ORDER BY m.reference_id", args).fetchall()

    @staticmethod
    def media_live(row, now_ms):
        return not (row["retired"] or row["source_retired"] or
                    min(row["source_deadline"], row["generation_deadline"]) < now_ms)

    def register_media(self, event, attachments, target_kind, target_id, now_ms):
        """Caller holds the short host guard; registration never takes a native lock."""
        generations = self.media_generations(event)
        refs = []
        for item in attachments:
            for row in generations:
                if (row["status"] != "ready" or row["sha256"] != item.get("sha256")
                        or type(row["ready_ms"]) is not int or type(row["first_seen_ms"]) is not int):
                    continue
                refs.append(dict(source="event:" + event["event_id"], target_kind=target_kind,
                    target_id=target_id, media_id=row["id"], first_seen_ms=row["first_seen_ms"],
                    ready_ms=row["ready_ms"], sha256=row["sha256"],
                    media_deadline_ms=row["ready_ms"] + self.store.media_retention_days * DAY_MS))
        # A pending provider may reuse an already registered, still-live generation.
        with self.db() as db:
            previous = self.media_refs(db, source="event:" + event["event_id"])
        for item in attachments:
            if any(ref["sha256"] == item.get("sha256") for ref in refs):
                continue
            for row in previous:
                if (row["target_kind"] == target_kind and row["target_id"] == target_id
                        and row["sha256"] == item.get("sha256") and self.media_live(row, now_ms)):
                    refs.append(self._media_reference(row))
        results = []
        for name in ("publication.sqlite3", "receiver.sqlite3"):
            registered = self._register_media_refs(name, refs, now_ms)
            if name == "publication.sqlite3":
                results = registered
        with self.db() as db:
            for ref, result in zip(refs, results):
                db.execute("""INSERT INTO host_media_ref VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(reference_id) DO UPDATE SET
                    media_deadline_ms=MIN(media_deadline_ms,excluded.media_deadline_ms),
                    retired=MAX(retired,excluded.retired)""", (result["reference_id"], *ref.values(), int(not result["live"])))
        live = {ref["sha256"] for ref, result in zip(refs, results) if result["live"]}
        if not {item["sha256"] for item in attachments} <= live:
            return None
        return tuple(result["reference_id"] for result in results if result["live"])

    def days(self, session_id):
        session = self.store.con.execute("SELECT account_id,retention_days FROM sessions WHERE id=? AND identity_epoch=?",
            (session_id, self.record["native_epoch"])).fetchone()
        account = self.store.get_account(session["account_id"]) if session else None
        return effective_message_days(self.store.capture_retention_days,
            account["retention_days"] if account else None, session["retention_days"] if session else None,
            retention_upper_cap(self.store.retention_critical_cap, self.cleanup_cap))

    def record_source(self, db, source, stamp, session_id, now_ms, *, upper=None):
        if source.startswith("command:"):
            days = min(self.store.command_retention_days,
                       retention_upper_cap(self.store.retention_critical_cap, self.cleanup_cap))
        else:
            days = self.days(session_id)
        deadline = stamp + days * DAY_MS
        if upper is not None:
            deadline = min(deadline, upper)
        db.execute("""INSERT INTO host_retention VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET
            deadline_ms=MIN(deadline_ms,excluded.deadline_ms),retired=MAX(retired,excluded.retired)""",
            (source, stamp, session_id, deadline, int(deadline < now_ms)))
        row = db.execute("SELECT deadline_ms,retired FROM host_retention WHERE source=?", (source,)).fetchone()
        if row["deadline_ms"] < now_ms and not row["retired"]:
            db.execute("UPDATE host_retention SET retired=1 WHERE source=?", (source,))
        return row["deadline_ms"], not row["retired"] and now_ms <= row["deadline_ms"]

    def record_event(self, db, event, now_ms):
        stamp = event.get("occurred_at")
        session_id = (event.get("session") or {}).get("id")
        if (event.get("native_account_uid") != self.record["native_uid"]
                or event.get("identity_epoch") != self.record["native_epoch"]
                or event.get("channel") != self.record["channel"]
                or not isinstance(session_id, str)
                or type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0):
            raise ProtocolError("HOST_RETENTION_SOURCE_UNVERIFIED")
        local = self.store.con.execute("""SELECT 1 FROM sessions s JOIN accounts a ON a.id=s.account_id
            WHERE s.id=? AND s.identity_epoch=? AND a.channel=? AND CAST(a.self_uid AS TEXT)=?""",
            (session_id, self.record["native_epoch"], self.record["channel"], self.record["native_uid"])).fetchone()
        if local is None:
            raise ProtocolError("HOST_RETENTION_SOURCE_UNVERIFIED")
        token(event["event_id"])
        return self.record_source(db, "event:" + event["event_id"], round(stamp * 1000), session_id, now_ms)

    def owner_scope(self, name):
        r = self.record
        return dict(owner="qtrade-local", scope=r["files"][name]["scope"],
                    owner_user_id=r["owner_user_id"], workbench_id=r["workbench_id"],
                    account_uid=r["native_uid"], channel=r["channel"])

    def validate(self):
        r = self.record
        if (r["version"] != 1 or r["kind"] != "institution-host"
                or r["channel"] not in ("qidian", "wechat")
                or type(r["native_epoch"]) is not int or r["native_epoch"] < 0
                or set(r["files"]) != set(HOST_FILES)):
            raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
        for field in ("institution_id", "workbench_id", "native_uid", "account_id"):
            token(r[field])
        channel, uid = r["channel"], r["native_uid"]
        native_scope = uid if channel == "qidian" else channel + ":" + uid
        relative = Path("institution-path-v1") / r["institution_id"] / r["workbench_id"] / "accounts" / hashlib.sha256(native_scope.encode()).hexdigest()
        if r["native_epoch"]:
            relative = relative / "epochs" / str(r["native_epoch"])
        if r["relative_root"] != relative.as_posix():
            raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
        if _capture_path_identity(self.root, directory=True) != r["root_identity"]:
            raise ProtocolError("HOST_RETENTION_FILE_CHANGED")
        for name in HOST_FILES:
            if _capture_path_identity(self.root / name) != r["files"][name]["identity"]:
                raise ProtocolError("HOST_RETENTION_FILE_CHANGED")
        _private_root(self.root)
        for name in ("publication.sqlite3", "receiver.sqlite3"):
            parts = [r["workbench_id"], uid]
            if name == "publication.sqlite3":
                parts.insert(0, r["owner_user_id"])
            if channel != "qidian":
                parts.append(channel)
            if r["files"][name]["scope"] != "xunjia:" + digest(parts):
                raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
        with _host_binding(self.root) as row:
            expected = [r["owner_user_id"], uid, r["workbench_id"]]
            if channel != "qidian":
                expected.append(channel)
            if row is None or json.loads(row[0]) != expected:
                raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")


def load_host_owner(store, data_dir, root):
    relative = Path(os.path.abspath(root)).relative_to(Path(os.path.abspath(data_dir))).as_posix()
    record = store.settings_get(_owner_key(relative))
    if record is None:
        return None
    if not isinstance(record, dict) or record.get("relative_root") != relative:
        raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
    owner = HostOwner(store, data_dir, record)
    owner.validate()
    return owner


def register_host_owner(store, data_dir, root, *, account, institution_id,
                        owner_user_id, workbench_id, epoch, publication_scope,
                        receiver_scope, now):
    root = Path(os.path.abspath(root))
    relative = root.relative_to(Path(os.path.abspath(data_dir))).as_posix()
    record = dict(version=1, kind="institution-host", account_id=account["id"],
                  institution_id=institution_id, owner_user_id=owner_user_id,
                  workbench_id=workbench_id, channel=account["channel"],
                  native_uid=str(account["self_uid"]), native_epoch=epoch,
                  relative_root=relative, root_identity=_capture_path_identity(root, directory=True),
                  files={name: {"identity": _capture_path_identity(root / name)} for name in HOST_FILES})
    record["files"]["publication.sqlite3"]["scope"] = publication_scope
    record["files"]["receiver.sqlite3"]["scope"] = receiver_scope
    owner = HostOwner(store, data_dir, record)
    owner.validate()
    key = _owner_key(relative)
    with _owner_registration(store, key) as (db, previous):
        if previous is not None and json.loads(previous[0]) != record:
            raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
        db.execute(_INSERT_OWNER,
                   (key, json.dumps(record), int(now * 1000), "system:host-retention"))
    return owner


def cleanup_retained_hosts(store, data_dir, *, now_ms, limit, cleanup_cap=None):
    """Daily local cleanup, including stopped accounts and retired epochs."""
    def resolve(entry):
        record = entry["value"]
        if entry["key"] != _owner_key(record["relative_root"]):
            raise ProtocolError("HOST_RETENTION_OWNER_MISMATCH")
        return HostOwner(store, data_dir, record, cleanup_cap=cleanup_cap)

    counts = _cleanup_owners(store.settings_list_prefix(HOST_OWNER_PREFIX), now_ms, limit, resolve, lambda: sqlite3.Error)
    from .capture_retention import cleanup_capture_transports
    capture = cleanup_capture_transports(store, data_dir, now_ms=now_ms,
        limit=max(0, limit - counts["scrubbed"]), cleanup_cap=cleanup_cap)
    for key in counts:
        counts[key] += capture[key]
    return counts
