"""Read-only native sources the institution collector consumes; mixed into AgentApp.

Every method only reads the bound account's local data or the WinAgent status
endpoints. None starts, logs in or sends from an account.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
from pathlib import Path

from ..adapters.base import Account

log = logging.getLogger("qtrade.app")

# The fixed ADB server port; each Qidian instance listens on ADB_PORT_BASE + seq.
ADB_PORT_BASE = 16000
# "degraded" is logged in with an impaired feature (screen locked, key retry), not offline.
NATIVE_READABLE_STATES = ("running", "degraded")
INLINE_MEDIA_BYTES = 2 * 1024 * 1024
WECHAT_DIRECTORY_LIMIT = 5000


def adb_serial(row):
    return row.get("adb_serial") or f"127.0.0.1:{ADB_PORT_BASE + int(row['seq'])}"


def _file_sha256(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


class XunjiaCollectorSources:
    def _legacy_xunjia_inbox_absent(self):
        # The retired inbox poller is never assembled; re-adding one blocks native sending.
        return getattr(self, "xunjia_inbox", None) is None

    def _xunjia_org_config(self, uid):
        return str(Path(self.data_dir) / "organization" / (uid + ".json"))

    def _xunjia_qidian_source(self, row, error):
        if row.get("state") not in NATIVE_READABLE_STATES or not row.get("self_uid"):
            raise RuntimeError(error)
        account = Account(id=row["id"], channel="qidian", state=row["state"], self_uid=row["self_uid"],
                          extra={"adb_serial": adb_serial(row)})
        return self._maindb_for_uid(str(row["self_uid"]), account)

    def _xunjia_v22_contacts(self, row):
        if row.get("channel") == "wechat":
            return {"contacts": self._xunjia_institution_friends(row), "org_state": "unreported"}
        from ..adapters.qidian.contacts import list_private_contacts
        source = self._xunjia_qidian_source(row, "collector_contacts_account_not_running")
        if not source.exists():
            raise RuntimeError("collector_contacts_source_unavailable")
        contacts = list_private_contacts(source.list_contact_source_rows())
        from ..adapters.qidian.org import OrgReadError, read_account_org
        if not hasattr(self, "_xunjia_org_cache"):
            self._xunjia_org_cache = {}
        try:
            organization = read_account_org(source, str(row["self_uid"]),
                self._xunjia_org_config(str(row["self_uid"])), cache=self._xunjia_org_cache)
        except OrgReadError as exc:
            organization = {"org_state": exc.state, "org_error": exc.code}
        return {"contacts": contacts, **organization}

    async def _xunjia_institution_presence(self, row):
        if row.get("channel") == "wechat":
            if self.accounts.busy(row["id"]):
                return {"state": "unknown", "code": "NATIVE_ACCOUNT_OPERATION_IN_PROGRESS"}
            report = await self.wechat_client.status()
            native = report.get("wechat", {})
            chatlog = report.get("chatlog", {})
            uid = native.get("wxid")
            if uid and uid != str(row["self_uid"]):
                return {"state": "offline", "code": "NATIVE_ACCOUNT_CHANGED", "self_uid": uid}
            if native.get("running") is False or native.get("logged_in") is False:
                return {"state": "offline", "code": "NATIVE_ACCOUNT_OFFLINE"}
            ready = (report.get("enabled") is True and native.get("running") is True
                     and native.get("logged_in") is True and uid == str(row["self_uid"])
                     and chatlog.get("running") is True and chatlog.get("key_ok") is True)
            return {"state": "online" if ready else "unknown", "self_uid": uid,
                    "code": "NATIVE_PRESENCE_CONFIRMED" if ready else "NATIVE_PRESENCE_UNVERIFIED"}
        from ..adapters.qidian.presence import NativePresenceProbe
        if self.accounts.busy(row["id"]):return {"state":"unknown","code":"NATIVE_ACCOUNT_OPERATION_IN_PROGRESS"}
        return await NativePresenceProbe(self.qidian_ui,clock=lambda:self.clock()/1000)(row)

    def _xunjia_institution_history_source(self, row):
        return self._xunjia_qidian_source(row, "collector_history_account_not_running")

    async def _xunjia_wechat_directory(self, row):
        # The session endpoint belongs to the native login, so fence both reads.
        for before in (True, False):
            presence = await self._xunjia_institution_presence(row)
            current = self.store.get_account(row["id"])
            if (presence.get("state") != "online" or not current
                    or current.get("self_uid") != row.get("self_uid")):
                raise RuntimeError("collector_directory_native_identity_unverified")
            if before:
                sessions = await self.wechat_client.sessions(limit=WECHAT_DIRECTORY_LIMIT)
        if len(sessions) >= WECHAT_DIRECTORY_LIMIT:
            error = RuntimeError("WECHAT_DIRECTORY_TRUNCATED")
            error.code = "WECHAT_DIRECTORY_TRUNCATED"
            raise error
        return sessions

    def _xunjia_institution_friends(self, row):
        if row.get("channel") == "wechat":
            from relay.protocol import wechat_peer
            # Existing WinAgent read endpoint; never starts or logs in an account.
            future = asyncio.run_coroutine_threadsafe(self._xunjia_wechat_directory(row), self.xunjia_v22_host.loop)
            sessions = future.result(timeout=30)
            contacts = []
            for item in sessions:
                native = item.get("userName") or item.get("talker") or item.get("native_id") or item.get("id")
                if not isinstance(native, str) or not native:
                    continue
                contacts.append({"peer_id": wechat_peer(native), "native_id": native,
                                 "name": str(item.get("nickName") or item.get("remark") or item.get("name") or ("文件传输助手" if native == "filehelper" else native)),
                                 "kind": "group" if native.endswith("@chatroom") else "private"})
            return contacts
        from ..adapters.qidian.contacts import list_private_contacts
        source = self._xunjia_qidian_source(row, "collector_contacts_account_not_running")
        if not source.exists():raise RuntimeError("collector_contacts_source_unavailable")
        return list_private_contacts(source.list_contact_source_rows())

    def _xunjia_media_attachment(self, descriptor, stored, attachments, files):
        """Return the descriptor state; large files are hashed and spooled by path, never loaded whole."""
        from relay.gateway_paths import MAX_FILE_BYTES
        size = stored.get("size") if stored else None
        status = stored.get("status", "pending") if stored else "pending"
        if not stored or type(size) is not int or not 0 < size <= MAX_FILE_BYTES:
            return status
        try:
            if size <= INLINE_MEDIA_BYTES:
                raw = self.media.read_file(descriptor["media_id"])
                if not raw:
                    # A "ready" record whose file retention already removed.
                    return "unavailable" if status == "ready" else status
                sha, length, inline = hashlib.sha256(raw).hexdigest(), len(raw), base64.b64encode(raw).decode("ascii")
            elif status == "ready" and stored.get("rel_path"):
                path = self.media.abs_path(stored["rel_path"])
                sha, length = _file_sha256(path)
                inline = None
                files[sha] = path
            else:
                return status
        except OSError:
            # Retention may remove the file between listing and reading it.
            return "unavailable"
        extension = mimetypes.guess_extension(stored.get("mime") or "") or ".bin"
        attachment = {"name": descriptor.get("name") or sha + extension, "sha256": sha, "size": length}
        if inline is not None:
            attachment["content_base64"] = inline
        attachments.append(attachment)
        descriptor.update(sha256=sha, size=length)
        return "ready"

    def _xunjia_institution_media(self, event):
        row = self.store.get_message(event.get("native_message_id"))
        raw = row["media_json"] if row else None
        items = json.loads(raw) if raw else event.get("media", [])
        attachments, media, files = [], [], {}
        for item in items:
            descriptor = dict(item)
            mid = descriptor.get("media_id")
            stored = self.media.get(mid) if type(mid) is int else None
            descriptor["state"] = self._xunjia_media_attachment(descriptor, stored, attachments, files)
            media.append(descriptor)
        if len(attachments) == len(media):
            state = "chunked" if files else "ready"
        else:
            # Only expired/removed files left: nothing further can arrive for this event.
            state = "failed" if all(m["state"] in ("ready", "unavailable", "expired", "failed") for m in media) else "pending"
        return {"attachments": attachments, "media": media, "media_state": state, "_media_files": files}

    async def _configure_xunjia_v22(self) -> None:
        from .institution import InstitutionCollectorHost
        try:
            if self.xunjia_v22_host is not None and not isinstance(self.xunjia_v22_host,InstitutionCollectorHost):
                raise ValueError("legacy_host_requires_explicit_migration")
            if self.xunjia_v22_host is None:
                self.xunjia_v22_host=await InstitutionCollectorHost.from_settings(
                    self.collector_reporting_settings,store=self.store,bus=self.bus,loop=asyncio.get_running_loop(),
                    data_dir=self.data_dir,legacy_inbox_disabled=self._legacy_xunjia_inbox_absent,
                    friends_provider=self._xunjia_institution_friends,organization_provider=self._xunjia_v22_contacts,
                    history_provider=self._xunjia_institution_history_source,presence_provider=self._xunjia_institution_presence,
                    media_provider=self._xunjia_institution_media,
                    clock=lambda:self.clock()/1000)
            await self.xunjia_v22_host.start()
            self.oss_start_error=""
        except Exception as exc:
            self.oss_start_error=getattr(exc,"reason","institution_collector_configuration_unavailable")
            self.collector_reporting_settings.state="error"
            log.error("Institution collector unavailable")
