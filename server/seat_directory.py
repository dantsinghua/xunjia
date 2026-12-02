"""Verified per-consumer workbench snapshots on the ordinary institutional directory database."""
from __future__ import annotations

import json
import math
import uuid

from relay.gateway_paths import CONTRACT, OFFLINE_SECONDS
from relay.institution_directory import collector_status
from relay.protocol import canonical, token


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ip_seat_request(
        consumer TEXT, holder TEXT, workbench TEXT, queried_uid TEXT, request_id TEXT NOT NULL,
        requested REAL NOT NULL, answered INTEGER NOT NULL, PRIMARY KEY(consumer,holder,workbench,queried_uid))""")
    db.execute("""CREATE TABLE IF NOT EXISTS ip_seat_directory(
        consumer TEXT, workbench TEXT, queried_uid TEXT, revision INTEGER NOT NULL, stamp REAL NOT NULL,
        body TEXT NOT NULL, PRIMARY KEY(consumer,workbench,queried_uid))""")
    db.execute("""CREATE TABLE IF NOT EXISTS ip_seat_open(
        consumer TEXT, holder TEXT, workbench TEXT, queried_uid TEXT, request_id TEXT NOT NULL,
        opened REAL NOT NULL, answer_stamp REAL, finished INTEGER NOT NULL,
        PRIMARY KEY(consumer,holder,workbench,queried_uid))""")


def _scope(consumer, owner, wb, uid):
    token(consumer);token(wb);token(uid)
    if not isinstance(owner,str) or not owner or len(owner)>160 or not owner.isprintable() or owner.strip()!=owner:
        raise ValueError('SEAT_DIRECTORY_HOLDER_INVALID')
    return consumer,owner,wb,uid


def _timestamp(value):
    return type(value) in (int,float) and 0<=value<2**53 and math.isfinite(value)


def _put_request(db,key,nonce,now):
    db.execute("""INSERT INTO ip_seat_request VALUES(?,?,?,?,?,?,0)
                  ON CONFLICT(consumer,holder,workbench,queried_uid) DO UPDATE SET
                  request_id=excluded.request_id,requested=excluded.requested,answered=0""",(*key,nonce,now))


def _sync(consumer,owner,nonce):
    return {'contract':CONTRACT,'op':'sync_account_claims','consumer_id':consumer,'holder_id':owner,'request_id':nonce}


def _open_round(db,key):
    return db.execute("""SELECT request_id,opened,answer_stamp,finished FROM ip_seat_open WHERE
                         consumer=? AND holder=? AND workbench=? AND queried_uid=?""",key).fetchone()


def _fresh(now,stamp):
    return stamp is not None and 0<=now-stamp<OFFLINE_SECONDS


def _active_open(front,now):
    return (front and not front['finished'] and _fresh(now,front['opened'])
            and (front['answer_stamp'] is None or _fresh(now,front['answer_stamp'])))


def request(directory, consumer, owner, wb, uid, now, *, force=False):
    """Commit the nonce before publication. No background refresh may supersede a live foreground round."""
    key=_scope(consumer,owner,wb,uid)
    if not _timestamp(now):raise ValueError('SEAT_DIRECTORY_TIME_INVALID')
    with directory.db() as db:
        _schema(db)
        db.execute('BEGIN IMMEDIATE')
        row=db.execute("""SELECT request_id,requested,answered FROM ip_seat_request
                          WHERE consumer=? AND holder=? AND workbench=? AND queried_uid=?""",key).fetchone()
        front=_open_round(db,key)
        if _active_open(front,now):
            return None if front['answer_stamp'] is not None else _sync(consumer,owner,front['request_id'])
        expired=bool(front and not front['finished'] and row and front['request_id']==row['request_id'])
        if not expired and row and row['answered'] and not force and 0<=now-row['requested']<10:
            return None
        if not expired and row and not row['answered']:
            return _sync(consumer,owner,row['request_id'])
        nonce=uuid.uuid4().hex
        _put_request(db,key,nonce,now)
        return _sync(consumer,owner,nonce)


def open_request(directory, consumer, owner, wb, uid, now):
    """Start one user-initiated read, independent of previous global, private, or background snapshots."""
    key=_scope(consumer,owner,wb,uid)
    if not _timestamp(now):raise ValueError('SEAT_DIRECTORY_TIME_INVALID')
    with directory.db() as db:
        _schema(db)
        db.execute('BEGIN IMMEDIATE')
        front=_open_round(db,key)
        if _active_open(front,now):
            return _sync(consumer,owner,front['request_id'])
        nonce=uuid.uuid4().hex
        _put_request(db,key,nonce,now)
        db.execute("""INSERT INTO ip_seat_open VALUES(?,?,?,?,?,?,NULL,0)
                      ON CONFLICT(consumer,holder,workbench,queried_uid) DO UPDATE SET
                      request_id=excluded.request_id,opened=excluded.opened,answer_stamp=NULL,finished=0""",(*key,nonce,now))
        return _sync(consumer,owner,nonce)


def finish_open(directory, consumer, owner, wb, uid, request_id):
    key=_scope(consumer,owner,wb,uid)
    if not isinstance(request_id,str):return False
    with directory.db() as db:
        _schema(db)
        db.execute('BEGIN IMMEDIATE')
        front=_open_round(db,key)
        now=directory.clock()
        if (not front or front['finished'] or front['request_id']!=request_id
                or not _fresh(now,front['opened']) or not _fresh(now,front['answer_stamp'])):
            return False
        db.execute("""UPDATE ip_seat_open SET finished=1 WHERE consumer=? AND holder=? AND workbench=?
                      AND queried_uid=? AND request_id=? AND finished=0""",(*key,request_id))
        return True


def accept(directory, consumer, owner, wb, uid, payload):
    """The caller must authenticate the envelope for this workbench, channel, queried UID and consumer queue."""
    key=_scope(consumer,owner,wb,uid)
    if (not isinstance(payload,dict) or payload.get('contract')!=CONTRACT or payload.get('op')!='account_claim_directory'
            or payload.get('consumer_id')!=consumer or payload.get('holder_id')!=owner
            or not isinstance(payload.get('request_id'),str)):
        return False
    rev=payload.get('revision');stamp=payload.get('updated_at')
    if type(rev) is not int or not 0<rev<2**63 or not _timestamp(stamp) or stamp>directory.clock()+60:
        return False
    accounts=payload.get('accounts');name=payload.get('workbench_name') or wb
    if not isinstance(name,str):return False
    try:
        directory._validate_directory_accounts(accounts,wb)
        body=canonical({'workbench_name':name,'accounts':accounts}).decode()
    except (TypeError,ValueError,OverflowError):
        return False
    snapshot_key=(consumer,wb,uid)
    with directory.db() as db:
        _schema(db)
        db.execute('BEGIN IMMEDIATE')
        req=db.execute("""SELECT request_id,answered FROM ip_seat_request WHERE
                          consumer=? AND holder=? AND workbench=? AND queried_uid=?""",key).fetchone()
        if not req or req['request_id']!=payload['request_id']:return False
        front=_open_round(db,key)
        foreground=front and not front['finished'] and front['request_id']==req['request_id']
        now=directory.clock()
        if foreground and (not _fresh(now,front['opened']) or not _fresh(now,stamp)):
            return False
        prior=db.execute("""SELECT revision,stamp,body FROM ip_seat_directory
                            WHERE consumer=? AND workbench=? AND queried_uid=?""",snapshot_key).fetchone()
        if prior and rev==prior['revision']:
            if stamp!=prior['stamp'] or body!=prior['body']:return False
        elif req['answered'] or prior and (rev<prior['revision'] or stamp<prior['stamp']):
            return False
        else:
            db.execute("""INSERT INTO ip_seat_directory VALUES(?,?,?,?,?,?)
                          ON CONFLICT(consumer,workbench,queried_uid) DO UPDATE SET
                          revision=excluded.revision,stamp=excluded.stamp,body=excluded.body""",(*snapshot_key,rev,stamp,body))
        if not req['answered']:
            db.execute("""UPDATE ip_seat_request SET answered=1 WHERE consumer=? AND holder=? AND workbench=?
                          AND queried_uid=? AND request_id=?""",(*key,req['request_id']))
        if foreground:
            db.execute("""UPDATE ip_seat_open SET answer_stamp=? WHERE consumer=? AND holder=? AND workbench=?
                          AND queried_uid=? AND request_id=? AND finished=0""",(stamp,*key,req['request_id']))
        return True


def _latest(rows):
    """Each response is a full workbench directory. Never resurrect a removed item by unioning old snapshots."""
    best={}
    for wb,stamp,body in rows:
        if wb not in best or stamp>best[wb][0]:
            best[wb]=stamp,[body]
        elif stamp==best[wb][0] and body not in best[wb][1]:
            best[wb][1].append(body)
    return best


def catalog(directory, consumer):
    token(consumer)
    with directory.db() as db:
        db.execute('BEGIN')
        local=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ip_seat_directory'").fetchone()
        if local:
            rows=db.execute("""SELECT workbench,stamp,body FROM ip_snapshot WHERE kind='directory'
                               UNION ALL SELECT workbench,stamp,body FROM ip_seat_directory WHERE consumer=?""",(consumer,)).fetchall()
    if not local:return directory.catalog()
    now=directory.clock();workbenches=[];online_pairs={}
    for wb,(stamp,values) in sorted(_latest(rows).items()):
        bodies=[json.loads(raw) for raw in values]
        maps=[{(item['channel'],item['account_uid']):item for item in body['accounts']} for body in bodies]
        stale=not 0<=now-stamp<OFFLINE_SECONDS
        accounts=[]
        for identity,item in maps[0].items():
            # If two sources have the same wall-clock time, a missing account stays
            # removed, and inconsistent details cannot establish availability.
            if any(identity not in m for m in maps[1:]):continue
            ambiguous=any(m[identity]!=item for m in maps[1:])
            online=not stale and item['online'] and not ambiguous
            row={**item,'available':online,'stale':not online,'updated_at':stamp,
                 'state':'conflict' if ambiguous else ('online' if online else 'offline'),
                 'capabilities':item.get('capabilities',[]) if online else []}
            if 'collector_status' in item:row['collector_status']=collector_status(item['collector_status'])
            accounts.append(row)
            if online:online_pairs.setdefault(identity,[]).append(row)
        workbenches.append({'workbench_id':wb,'name':bodies[0].get('workbench_name') or wb,
                            'updated_at':stamp,'stale':stale,'accounts':accounts})
    for matches in online_pairs.values():
        if len(matches)>1:
            for row in matches:row.update(available=False,stale=True,state='conflict')
    return {'workbenches':workbenches,'contract':CONTRACT,'offline_seconds':OFFLINE_SECONDS}


def contacts(directory, consumer, owner, wb, uid):
    """Keep the normal contact/organization projection; only the account lookup belongs to this seat."""
    from types import SimpleNamespace
    from relay.institution_directory import InstitutionDirectory
    _scope(consumer,owner,wb,uid)
    view=SimpleNamespace(db=directory.db,_organization_rows=directory._organization_rows,
                         catalog=lambda:catalog(directory,consumer))
    view.account=InstitutionDirectory.account.__get__(view)
    return InstitutionDirectory.contacts(view,wb,uid,owner)
