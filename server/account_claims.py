"""Consumer-side account ownership. The authenticated ITS envelope supplies the physical scope."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

from relay.gateway_paths import CONTRACT
from relay.protocol import canonical
from .upgrade_config_io import atomic_write


KEY = 'account_claim'
CONSUMER_FILE = 'account-consumer-id.json'
CAPABILITY = 'negotiation-v22-account-claim'
_RESULT_ID = ('request_id','consumer_id','holder_id')


def _id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}', value) is not None


def _holder(value):
    return isinstance(value, str) and 0 < len(value) <= 160 and value.isprintable()


def _generation(value):
    return type(value) is int and 0 <= value < 2**63 - 1


def _nonce(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def load_consumer_id(state_dir):
    """Install one private stable ID per consumer backend, serializing first use across workers."""
    folder = Path(state_dir)
    if not folder.is_absolute() or folder == folder.parent or folder.resolve() != folder:
        raise ValueError('ACCOUNT_CONSUMER_STATE_INVALID')
    folder.mkdir(mode=0o700, exist_ok=True)
    file = folder / CONSUMER_FILE
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(dfd, fcntl.LOCK_EX)
        try:
            fd = os.open(CONSUMER_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except FileNotFoundError:
            value = uuid.uuid4().hex
            atomic_write(file, json.dumps(value).encode(), sync_parent=True)
            return value
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1 or info.st_uid not in (0, os.geteuid()) or info.st_size > 1024):
                raise ValueError('ACCOUNT_CONSUMER_STATE_INVALID')
            try:value = json.load(stream)
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError('ACCOUNT_CONSUMER_STATE_INVALID') from None
            if not _id(value):
                raise ValueError('ACCOUNT_CONSUMER_STATE_INVALID')
            return value
    finally:
        os.close(dfd)


def claim_reply_path(institution_id, workbench, channel, uid, consumer_id):
    identity = ['qtrade-account-claim-result-v1', institution_id, workbench, channel, uid, consumer_id]
    return 'xc' + base64.b32encode(hashlib.sha256(canonical(identity)).digest()).decode('ascii')[:18].lower()


def advertised_claim(value):
    """Missing legacy capability is different from a capable collector reporting an unclaimed legacy context."""
    if not isinstance(value, dict) or not _generation(value.get('generation')):
        return None
    state, gen = value.get('state'), value['generation']
    if state == 'free' and value.get('consumer_id') in ('',None) and value.get('holder_id') in ('',None):
        return {'state':state, 'generation':gen}
    if state == 'occupied' and _id(value.get('consumer_id')) and _holder(value.get('holder_id')):
        return {k:value[k] for k in ('state','generation','consumer_id','holder_id')}
    if (state == 'legacy' and gen == 0 and value.get('consumer_id') in ('',None) and value.get('holder_id') in ('',None)
            and isinstance(value.get('context_sha256'),str) and re.fullmatch(
            '[0-9a-f]{64}',value['context_sha256'])):
        return {k:value[k] for k in ('state','generation','context_sha256')}
    return None


def _scope(consumer_id, holder_id, workbench, uid):
    if not _id(consumer_id) or not _holder(holder_id) or not _id(workbench) or not _id(uid):
        raise ValueError('ACCOUNT_CLAIM_SCOPE_INVALID')
    return [consumer_id, holder_id, workbench, uid]


def _request_in_scope(record, prefs, scope):
    if not isinstance(record,dict) or record.get('scope') != scope or record.get('wire_epoch') != prefs.get('relay_wire_epoch'):
        return False
    req=record.get('request')
    if not isinstance(req,dict):return False
    return (req.get('contract')==CONTRACT and req.get('op')=='claim_account' and _nonce(req.get('request_id'))
            and req.get('consumer_id')==scope[0] and req.get('holder_id')==scope[1]
            and _generation(req.get('expected_generation')) and _generation(record.get('grant_generation'))
            and record['grant_generation'] in (req['expected_generation'],req['expected_generation']+1)
            and _nonce(req.get('renewal_challenge')) and _id(req.get('context_id')) and req['context_id']==prefs.get('context_id')
            and _generation(req.get('context_version')) and req['context_version']>0
            and _generation(prefs.get('context_version')) and prefs['context_version']>0)


def _same_request(payload, req):
    return (isinstance(payload,dict) and payload.get('contract')==CONTRACT and payload.get('op')=='account_claim_result'
            and all(payload.get(k)==req[k] for k in _RESULT_ID))


def _grant_matches(record,payload):
    req=record['request']
    return (_same_request(payload,req) and payload.get('status')=='granted'
            and _generation(payload.get('generation')) and payload['generation']==record['grant_generation']
            and payload.get('context_id')==req['context_id'] and _generation(payload.get('context_version'))
            and payload['context_version']>=req['context_version']
            and payload.get('renewal_challenge')==req['renewal_challenge'])


def _current_version(prefs, result):
    version=prefs.get('context_version')
    if version==result['context_version']:return True
    fence=prefs.get('claim_fence_version')
    return (version>result['context_version'] and isinstance(fence,dict)
            and fence=={'request_id':result['request_id'],'version':version})


def begin_claim(prefs, consumer_id, holder_id, workbench, uid, advert, *, allow_legacy=False, refresh=False):
    """Persist inside the binding transaction before publication. allow_legacy requires that exact pre-existing binding."""
    scope=_scope(consumer_id, holder_id, workbench, uid)
    saved=prefs.get(KEY)
    record=saved if isinstance(saved,dict) and saved.get('scope')==scope else {}
    ad=advertised_claim(advert)
    observed=record.get('observed_generation',-1)
    if ad is not None and type(observed) is int and ad['generation']<observed:
        return prefs,None
    related=_request_in_scope(record,prefs,scope)
    blocked=None
    if ad is None:blocked='unsupported'
    elif ad['state']=='occupied' and (ad['consumer_id'],ad['holder_id'])!=(consumer_id,holder_id):blocked='occupied'
    elif ad['state']=='legacy' and not (allow_legacy or related and record.get('legacy') is True):blocked='legacy'
    if blocked:
        stopped={'scope':scope,'state':blocked,'advert':ad,'observed_generation':ad['generation'] if ad else observed}
        return (prefs if record==stopped and prefs.get('context_ready') is False else {**prefs,'context_ready':False,KEY:stopped}),None
    if not _id(prefs.get('context_id')) or not _generation(prefs.get('context_version')) or not prefs['context_version']:
        raise ValueError('ACCOUNT_CLAIM_CONTEXT_INVALID')
    if related:
        req=record['request']
        if record.get('state')=='pending' and prefs['context_version']==req['context_version'] and (
                ad['generation']==req['expected_generation'] or ad['state']=='occupied' and ad['generation']==record['grant_generation']):
            return prefs,dict(req)
        if not refresh and claim_ready(prefs,consumer_id,holder_id,workbench,uid,ad):
            return prefs,None
    request={'contract':CONTRACT,'op':'claim_account','consumer_id':consumer_id,'holder_id':holder_id,
             'request_id':uuid.uuid4().hex,'expected_generation':ad['generation'],
             'context_id':prefs['context_id'],'context_version':prefs['context_version'],'renewal_challenge':uuid.uuid4().hex}
    state={'scope':scope,'request':request,'state':'pending','wire_epoch':prefs.get('relay_wire_epoch'),
           'legacy':ad['state']=='legacy','observed_generation':ad['generation'],
           'grant_generation':ad['generation']+(ad['state']!='occupied')}
    return {**prefs,'context_ready':False,KEY:state},dict(request)


def accept_claim(prefs, consumer_id, holder_id, workbench, uid, payload):
    """Only pass a decoded envelope from this consumer's reply path with its verified physical account binding."""
    scope=_scope(consumer_id,holder_id,workbench,uid)
    record=prefs.get(KEY)
    if not _request_in_scope(record,prefs,scope) or not _same_request(payload,record['request']):
        return prefs
    req=record['request']; held=record.get('state')=='held'
    prior=record.get('result')
    if (not held and (record.get('state')!='pending' or prefs['context_version']!=req['context_version'])
            or held and (not _grant_matches(record,prior) or not _current_version(prefs,prior))):
        return prefs
    status=payload.get('status');gen=payload.get('generation')
    if not _generation(gen):return prefs
    if status=='conflict':
        reason=payload.get('reason')
        # Conflicts carry request identity and generation but no context or challenge.
        if not isinstance(reason,str) or not re.fullmatch('[A-Z][A-Z0-9_]{0,79}',reason):return prefs
        return {**prefs,'context_ready':False,KEY:{**record,'state':'conflict','reason':reason,'result':None,
                            'observed_generation':max(gen,record['observed_generation'])}}
    if not _grant_matches(record,payload):return prefs
    result={k:payload[k] for k in ('contract','op',*_RESULT_ID,'status','generation','context_id','context_version','renewal_challenge')}
    if held:
        if result==prior:return prefs
        return {**prefs,'context_ready':False,KEY:{**record,'state':'conflict','reason':'ACCOUNT_CLAIM_RESULT_CHANGED','result':None}}
    return {**prefs,'context_ready':False,'context_version':result['context_version'],
            KEY:{**record,'state':'held','result':result,'observed_generation':gen}}


def claim_ready(prefs, consumer_id, holder_id, workbench, uid, advert):
    scope=_scope(consumer_id,holder_id,workbench,uid)
    record=prefs.get(KEY)
    if not _request_in_scope(record,prefs,scope) or record.get('state')!='held':
        return False
    result=record.get('result')
    ad=advertised_claim(advert)
    return (_grant_matches(record,result) and _current_version(prefs,result)
            and ad is not None and ad['state']=='occupied'
            and (ad['consumer_id'],ad['holder_id'],ad['generation'])==(consumer_id,holder_id,result['generation']))
