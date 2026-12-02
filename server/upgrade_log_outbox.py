"""Freeze a redacted upgrade result independently of transient installer log files."""
import hashlib
import json
import time
import uuid


def _generation(db, job_id):
    row = db.execute('SELECT state,code,target_build,package_sha256,result FROM job WHERE id=?', (job_id,)).fetchone()
    if not row or row[0] not in ('succeeded','failed','unknown') or row[1] == 'UPGRADE_OPERATOR_REVOKED':
        return None
    # A new terminal outcome gets its own delivery. File retention and clock changes do not.
    from .upgrade_diagnostics import _object
    fields=list(row[:4])+[_object(row[4])]
    codes=[]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_event'").fetchone():
        # A later terminal event can complete a previously incomplete recovery/health report.
        codes=[r[0] for r in db.execute('SELECT DISTINCT code FROM upgrade_event WHERE job_id=? AND phase=? ORDER BY code',
                                                (job_id,row[0]))]
    fields.append(codes)
    payload = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(payload).hexdigest()


def _table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS upgrade_log_outbox(
        job_id TEXT NOT NULL,generation TEXT NOT NULL,sha256 TEXT NOT NULL,body BLOB,
        delivery TEXT NOT NULL,PRIMARY KEY(job_id,generation))""")


def freeze_report(store, job_id):
    from .upgrade_diagnostics import log_text, publish_terminal_notice
    publish_terminal_notice(store,job_id)
    with store.db() as db:
        _table(db)
        generation = _generation(db, job_id)
        if generation is None or db.execute('SELECT 1 FROM upgrade_log_outbox WHERE job_id=? AND generation=?',
                                             (job_id,generation)).fetchone():
            return generation
    raw = log_text(store,job_id).encode('utf8')
    digest = hashlib.sha256(raw).hexdigest()
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if _generation(db,job_id) != generation:
            return None
        delivery=_prior_attempt_without_receipt(db,job_id,table_exists=True)
        db.execute('INSERT OR IGNORE INTO upgrade_log_outbox VALUES(?,?,?,?,?)',
                   (job_id,generation,digest,raw,json.dumps(delivery)))
    return generation


def _prior_attempt_without_receipt(db, job_id, *, table_exists):
    if table_exists and db.execute('SELECT 1 FROM upgrade_log_outbox WHERE job_id=? LIMIT 1',(job_id,)).fetchone():
        return {}
    prior=db.execute("SELECT 1 FROM setting WHERE key=?",('log_delivery:'+job_id,)).fetchone()
    if prior:
        # Keep the existing evidence intact. Without a current receipt another upload is unsafe.
        return {'state':'unknown','code':'PREVIOUS_LOG_CONTENT_UNCONFIRMED'}
    return {}


def report_status(store, job_id):
    """The page and the sender observe the same generation in the outbox."""
    with store.db() as db:
        db.execute('BEGIN')
        exists=bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_log_outbox'").fetchone())
        if exists:
            generation=_generation(db,job_id)
            row=db.execute('SELECT delivery FROM upgrade_log_outbox WHERE job_id=? AND generation=?',
                           (job_id,generation)).fetchone()
            if row:return delivery_status(json.loads(row[0])) or {'state':'pending'}
        return _prior_attempt_without_receipt(db,job_id,table_exists=exists) or {'state':'pending'}


def delivery_status(record):
    return {k:v for k,v in record.items() if k not in ('generation','attempt')}


def _save(db, job_id, generation, record):
    db.execute('UPDATE upgrade_log_outbox SET delivery=?,body=CASE WHEN ? THEN NULL ELSE body END '
               'WHERE job_id=? AND generation=?',
               (json.dumps(record),record['state']=='uploaded',job_id,generation))


def claim(store, job_id, generation, queue):
    from deploy.process_identity import owner_identity, owner_state
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if _generation(db,job_id)!=generation:
            return {'state':'pending'}, None
        row = db.execute('SELECT sha256,body,delivery FROM upgrade_log_outbox WHERE job_id=? AND generation=?',
                         (job_id,generation)).fetchone()
        previous = json.loads(row['delivery'])
        if previous.get('state')=='sending':
            execution = owner_state(previous.get('executor'))
            if execution!='alive':
                previous.update(state='unknown',code='LOG_UPLOAD_EXECUTOR_INTERRUPTED' if execution=='ended' else 'LOG_UPLOAD_EXECUTOR_UNPROVEN')
                _save(db,job_id,generation,previous)
            return previous,None
        if previous.get('state') in ('unknown','uploaded') or (previous and time.time()-previous.get('at',0)<300):
            return previous,None
        raw=row['body']
        if raw is None or hashlib.sha256(raw).hexdigest()!=row['sha256']:
            raise ValueError('LOG_OUTBOX_INTEGRITY_FAILED')
        record={'state':'sending','sha256':row['sha256'],'at':time.time(),'queue':queue,'executor':owner_identity(),
                'generation':generation,'attempt':uuid.uuid4().hex}
        _save(db,job_id,generation,record)
        return record,raw


def finish(store, job_id, record):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT delivery FROM upgrade_log_outbox WHERE job_id=? AND generation=?',
                       (job_id,record['generation'])).fetchone()
        saved=json.loads(row[0]) if row else {}
        if saved.get('attempt')==record['attempt'] and saved.get('state')=='sending':
            _save(db,job_id,record['generation'],record)
