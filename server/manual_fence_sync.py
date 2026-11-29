"""Recover one peer's missing human-takeover barrier from an authenticated context handshake."""
import json
from relay.protocol import ProtocolError, validate_fence


def pause_peer(store, tx, thread_id):
    members = tx.execute('SELECT p.member_id FROM xj2_peer p JOIN xj2_group g ON g.group_id=p.group_id '
                         'WHERE p.thread_id=? AND g.archived=0', (thread_id,)).fetchall()
    for member in members:
        tx.execute('UPDATE xj2_peer SET send_allowed=0,control_version=control_version+1 WHERE member_id=? AND send_allowed<>0',
                   (member['member_id'],))
        store._cancel_commands(tx, member_id=member['member_id'], reason='NATIVE_HUMAN_FENCE_SYNC')


def begin(store, tx, owner, binding, prefs, command_id):
    command = tx.execute('SELECT c.* FROM xj2_command c JOIN xj2_group g ON c.group_id=g.group_id '
                         'WHERE c.command_id=? AND g.owner_id=?', (command_id,owner)).fetchone()
    if not command or command['state'] != 'CANCELLED' or command['native_id'] is not None:
        raise ValueError('MANUAL_FENCE_REJECTION_REQUIRED')
    result = json.loads(command['result_json'])
    wire = result.get('wire', {})
    thread = store.require_current_thread(tx, owner, command['thread_id'])
    epoch = store.account_epoch(tx, owner, binding['account_uid'], workbench_id=binding['workbench_id'], require_complete=True)
    identity = {'context_id':prefs['context_id'], 'workbench_id':binding['workbench_id'], 'account_uid':binding['account_uid'],
                'owner_user_id':owner, 'peer_id':thread['peer_uid'], 'account_epoch':epoch, 'command_id':command_id,
                'content_hash':command['content_hash'], 'kind':'manual_send'}
    if (any(wire.get(key) != value for key,value in identity.items()) or command['account_epoch'] != epoch
            or json.loads(command['basis_json']).get('binding_version') != binding['version']
            or store.group_is_retired(tx,owner,command['group_id'])):
        raise ValueError('MANUAL_FENCE_CONTEXT_CHANGED')
    rejection = {'status':'CANCELLED', 'evidence':'manual-fence-not-observed', 'native_id':None}
    if set(result.get('terminal_statuses',())) != {'CANCELLED'} or rejection not in result.get('receipts',()):
        raise ValueError('MANUAL_FENCE_REJECTION_REQUIRED')
    previous_version = wire.get('receiver_fence_version',0)
    now = store.clock()
    active = prefs.get('manual_fence_sync')
    if active:
        if active['command_id'] != command_id:
            raise ValueError('MANUAL_FENCE_SYNC_IN_PROGRESS')
        if now - active['requested_at'] < 60:
            return 'requested'
    elif thread['receiver_fence_version'] > previous_version:
        return 'synchronized'
    if (thread['receiver_fence_version'] < previous_version or
            (thread['receiver_fence_version'] == previous_version and
             (thread['receiver_fence_id'] or '') != wire.get('receiver_fence_id',''))):
        raise ValueError('MANUAL_FENCE_LOCAL_CONFLICT')
    # Reusing the same context ID preserves the workspace. A new handshake version
    # makes the receiver's signed response unique, including after service restart.
    prefs['context_version'] = max(int(now*1000000),prefs['context_version']+1)
    prefs['manual_fence_sync'] = {'command_id':command_id, 'thread_id':thread['thread_id'], 'peer_id':thread['peer_uid'],
                                 'epoch':epoch, 'binding_version':binding['version'], 'requested_at':now}
    pause_peer(store,tx,thread['thread_id'])
    store.audit(tx,owner,'manual_fence_sync_requested',command_id,{'context_version':prefs['context_version']})
    return 'requested'


def complete(store,tx,owner,binding,prefs,payload):
    active = prefs['manual_fence_sync']
    epoch = store.account_epoch(tx,owner,binding['account_uid'],workbench_id=binding['workbench_id'],require_complete=True)
    if binding['version'] != active['binding_version'] or not (active['epoch'] == epoch == payload.get('account_epoch')):
        return False
    target = payload['peers'].get(active['peer_id'])
    if not isinstance(target,dict) or not target.get('receiver_fence_id'):
        return False
    try:
        validate_fence(target,'receiver_fence_id','receiver_fence_version')
    except ProtocolError:
        return False
    thread = store.require_current_thread(tx,owner,active['thread_id'])
    if thread['peer_uid'] != active['peer_id']:
        return False
    version, fence = target['receiver_fence_version'], target['receiver_fence_id']
    # An equal proof can complete only if a genuine newer event raced the handshake.
    command = tx.execute('SELECT result_json FROM xj2_command WHERE command_id=?',(active['command_id'],)).fetchone()
    if not command or version <= json.loads(command['result_json'])['wire'].get('receiver_fence_version',0):
        return False
    if version < thread['receiver_fence_version'] or (version == thread['receiver_fence_version'] and fence != thread['receiver_fence_id']):
        return False
    peer = prefs.setdefault('context_peers',{}).setdefault(thread['peer_uid'],{})
    known = peer.get('receiver_fence_version',0)
    if version < known or (version == known and fence != peer.get('receiver_fence_id')):
        return False
    pause_peer(store,tx,thread['thread_id'])
    if version > thread['receiver_fence_version']:
        tx.execute('UPDATE xj2_thread SET receiver_fence_id=?,receiver_fence_version=? WHERE thread_id=?',
                   (fence,version,thread['thread_id']))
    # A control snapshot does not prove receipt or analysis of any raw message.
    peer.update(receiver_fence_id=fence,receiver_fence_version=version)
    del prefs['manual_fence_sync']
    store.audit(tx,owner,'manual_fence_sync_completed',active['command_id'],{'fence_version':version,'context_version':prefs['context_version']})
    return True
