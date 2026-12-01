"""Service-only archive retention; the collector's shared contract stays unchanged."""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
import tempfile
import time

from relay.gateway_paths import HISTORY_SECONDS
from relay.institution_archive import InstitutionArchive as BaseInstitutionArchive, MediaIntegrityError
from relay.protocol import ProtocolError
from .db import sqlite_rows
from .retention_cursor import ensure_singleton_cursor, singleton_page


def _has_reference(db, wb, uid, digest, since):
    return (db.execute("SELECT 1 FROM ip_native_media_ref WHERE workbench=? AND account=? AND hash=? AND stamp>=? LIMIT 1",
                       (wb, uid, digest, since)).fetchone()
            or db.execute("SELECT 1 FROM ip_archive_media WHERE workbench=? AND account=? AND hash=? AND stamp>=? LIMIT 1",
                          (wb, uid, digest, since)).fetchone())


def _verified(content, size, digest):
    return content is not None and len(content) == size and hashlib.sha256(content).hexdigest() == digest


class InstitutionArchive(BaseInstitutionArchive):
    def __init__(self, root, *, clock=time.time, db_timeout=20):
        self.db_timeout=db_timeout
        super().__init__(root,clock=clock)
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS ip_media_content(workbench TEXT,account TEXT,hash TEXT,size INTEGER,data BLOB NOT NULL,stored_at REAL,PRIMARY KEY(workbench,account,hash))")
            db.execute("CREATE TABLE IF NOT EXISTS ip_media_cache(workbench TEXT,account TEXT,hash TEXT,observed_at REAL NOT NULL,cached_at REAL,pruned_at REAL,code TEXT,PRIMARY KEY(workbench,account,hash))")
            ensure_singleton_cursor(db, 'ip_archive_cleanup')
            # Rows written by a rolled-back release without the media index would
            # otherwise look unreferenced to prune(); re-index them idempotently.
            db.execute("""INSERT OR IGNORE INTO ip_archive_media
                SELECT a.workbench,a.account,json_extract(j.value,'$.sha256'),a.id,a.stamp
                FROM ip_archive a,json_each(a.body,'$.media') j
                WHERE json_extract(j.value,'$.sha256') IS NOT NULL""")

    def db(self):
        return sqlite_rows(self.path, timeout=self.db_timeout, full_sync=True)

    def _chunk(self, wb, uid, payload):
        # Validation, duplicate handling and durable assembly belong to the
        # shared implementation. Persist the resulting bytes before returning
        # to the service manifest handler, which then acknowledges the input.
        super()._chunk(wb,uid,payload)
        h=payload['sha256']
        with self.db() as db:
            media=db.execute("SELECT size,state FROM ip_media WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
            stored=db.execute("SELECT 1 FROM ip_media_content WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
        if media is None or media['state']!='ready' or stored:return
        target=self._checked_media_path(wb,uid,h)
        content=target.read_bytes()
        if not _verified(content, media['size'], h):raise MediaIntegrityError("附件内容校验失败")
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO ip_media_content VALUES(?,?,?,?,?,?)",(wb,uid,h,media['size'],content,self.clock()))
            db.execute("INSERT OR IGNORE INTO ip_media_cache(workbench,account,hash,observed_at,code) VALUES(?,?,?,?,'CACHED')",(wb,uid,h,self.clock()))

    def page(self, wb, uid, *, before=None, limit=50, peer=None):
        result=super().page(wb,uid,before=before,limit=limit,peer=peer)
        missing = [m for item in result['items'] for m in item['media'] if m.get('sha256') and not m['download_ready']]
        if missing:
            # 一次读取本页缺少缓存的附件标识；账号与工作台在 SQL 中共同限定。
            hashes = list(dict.fromkeys(m['sha256'] for m in missing))
            with self.db() as db:
                ready = {row[0] for row in db.execute(
                    "SELECT hash FROM ip_media_content WHERE workbench=? AND account=? AND hash IN (SELECT value FROM json_each(?))",
                    (wb, uid, json.dumps(hashes)))}
            for media in missing:
                media['download_ready'] = media['sha256'] in ready
        return result

    def media(self, wb, uid, h):
        try:return super().media(wb,uid,h)
        except MediaIntegrityError:raise
        except LookupError:
            # Restore only a missing cache for a currently authorized reference.
            # The parent performs the final reference, size and hash checks.
            target=self._checked_media_path(wb,uid,h)
            if target.exists():raise
            with self.db() as db:
                recent=self.clock()-HISTORY_SECONDS
                reference = _has_reference(db, wb, uid, h, recent)
                state=db.execute("SELECT state FROM ip_media WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
            if not reference or state is None or state['state']!='ready':raise
            self._restore_media(wb,uid,h)
            return super().media(wb,uid,h)

    def _checked_media_path(self, wb, uid, h):
        if not re.fullmatch(r"[a-f0-9]{64}",h):raise ProtocolError("ARCHIVE_STORED_HASH_INVALID")
        target=self._media_path(wb,uid,h)
        if (target.is_symlink() or any(parent.is_symlink() for parent in target.parents)
                or not target.resolve().is_relative_to(self.root.resolve())):
            raise ProtocolError("ARCHIVE_MEDIA_STORAGE_CHANGED")
        return target

    def _restore_media(self, wb, uid, h):
        """A recent authorized reference may reconstruct its cache from SQLite."""
        with self.db() as db:
            row=db.execute("SELECT size,data FROM ip_media_content WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
        if row is None:return
        content=bytes(row['data'])
        if not _verified(content, row['size'], h):raise MediaIntegrityError("附件内容校验失败")
        target=self._checked_media_path(wb,uid,h);target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd,temp=tempfile.mkstemp(prefix='.media-',dir=target.parent)
        try:
            with os.fdopen(fd,'wb') as stream:
                stream.write(content);stream.flush();os.fsync(stream.fileno())
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                os.replace(temp,target);target.chmod(0o600)
                db.execute("INSERT INTO ip_media_cache VALUES(?,?,?,?,?,NULL,'CACHED') ON CONFLICT(workbench,account,hash) DO UPDATE SET cached_at=excluded.cached_at,pruned_at=NULL,code='CACHED'",(wb,uid,h,self.clock(),self.clock()))
        finally:
            if os.path.exists(temp):os.unlink(temp)

    def prune(self, *, limit=500):
        """Expire redundant media files; preserve history, references and content."""
        if type(limit) is not int or not 1<=limit<=1000:raise ValueError("ARCHIVE_CLEANUP_LIMIT_INVALID")
        now=self.clock();cutoff=now-30*86400;limit=min(limit,50)
        report={"history_removed":0,"media_removed":0,"protected":0,"observing":0,
                "retention_days":7,"download_retention_days":30,"command_ledgers_touched":False,
                "history_preserved":True,"more_pending":False}
        with self.db() as db:
            query = "SELECT rowid AS position,* FROM ip_media WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?"
            rows = singleton_page(db, 'ip_archive_cleanup', 'SELECT COALESCE(MAX(rowid),0) FROM ip_media', query, limit)
        for row in rows:
            wb,uid,h=row['workbench'],row['account'],row['hash']
            with self.db() as db:
                db.execute("INSERT OR IGNORE INTO ip_media_cache(workbench,account,hash,observed_at) VALUES(?,?,?,?)",(wb,uid,h,now))
                cache=db.execute("SELECT * FROM ip_media_cache WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
            stamp=cache['cached_at'] if cache['cached_at'] is not None else row['received_at']
            if type(stamp) not in (int,float) or not math.isfinite(stamp) or stamp<=0:stamp=cache['observed_at']
            if stamp>cutoff:
                report['observing']+=1;continue
            if cache['pruned_at'] is not None:continue
            if row['state']!='ready':
                report['protected']+=1
                with self.db() as db:db.execute("UPDATE ip_media_cache SET code='INCOMPLETE_MEDIA_PRESERVED' WHERE workbench=? AND account=? AND hash=?",(wb,uid,h))
                continue
            target=self._checked_media_path(wb,uid,h)
            with self.db() as db:stored=db.execute("SELECT size,data FROM ip_media_content WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
            content=bytes(stored['data']) if stored is not None else target.read_bytes() if target.is_file() else None
            if not _verified(content, row['size'], h):
                report['protected']+=1
                with self.db() as db:db.execute("UPDATE ip_media_cache SET code='CONTENT_NOT_VERIFIED' WHERE workbench=? AND account=? AND hash=?",(wb,uid,h))
                continue
            # Commit verified bytes before unlink; a crash can only leave an extra copy.
            with self.db() as db:
                db.execute("INSERT OR IGNORE INTO ip_media_content VALUES(?,?,?,?,?,?)",(wb,uid,h,row['size'],content,now))
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current=db.execute("SELECT cached_at,pruned_at FROM ip_media_cache WHERE workbench=? AND account=? AND hash=?",(wb,uid,h)).fetchone()
                if current is None or current['cached_at']!=cache['cached_at'] or current['pruned_at'] is not None:continue
                # A currently readable reference protects concurrent FileResponse
                # readers; the next hourly round retries after it leaves the view.
                recent=now-HISTORY_SECONDS-3600
                if _has_reference(db, wb, uid, h, recent):
                    report['protected']+=1
                    db.execute("UPDATE ip_media_cache SET code='RECENT_MEDIA_REFERENCE' WHERE workbench=? AND account=? AND hash=?",(wb,uid,h))
                    continue
                target=self._checked_media_path(wb,uid,h)
                existed=target.is_file();target.unlink(missing_ok=True)
                db.execute("UPDATE ip_media_cache SET pruned_at=?,code='FILE_CACHE_PRUNED' WHERE workbench=? AND account=? AND hash=?",(now,wb,uid,h))
            report['media_removed']+=int(existed)
        return report
