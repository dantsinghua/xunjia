"""Bounded adjudication x proof matrix through the actual signed Inbox path."""
import json

import pytest

from relay.protocol import envelope
from server.negotiation.prices import InvalidFact
from server.negotiation.store import native_sent_at
from tests.acceptance.test_dpr_native_echo_chain_20261103 import chain


DECISIONS={
    'none':None,
    'sent-same':('SENT','native-A'),
    'sent-different':('SENT','native-B'),
    'failed':('FAILED',None),
    'cancelled':('CANCELLED',None),
}


@pytest.mark.parametrize('decision',DECISIONS)
@pytest.mark.parametrize('proof',['old-complete-replay','new-evidence','old-no-time-first-trusted'])
def test_active_delivery_decision_distinguishes_old_complete_proof_from_new_evidence(chain,decision,proof):
    chain.apply(chain.receipt)
    if proof=='old-complete-replay':chain.apply(chain.echo())
    elif proof=='old-no-time-first-trusted':chain.apply(chain.echo(None))
    other=dict(chain.receipt['payload'],native_id='native-B',evidence='independent-native-B',
               executed_at=chain.native_time+1)
    conflict=envelope(chain.binding,'receipt',other,message_id='conflicting-B',peer_id=chain.wire['peer_id'],
        command_id=chain.cid,content_hash=chain.wire['content_hash'],control_version=chain.wire['control_version'],
        created_at=chain.clock(),expires_at=chain.clock()+300)
    chain.apply(conflict)
    commands=chain.service.commands_core
    assert commands.get('owner',chain.cid)['state']=='UNKNOWN'
    chosen=DECISIONS[decision]
    if chosen is not None:
        review=commands.review('owner',chain.cid)
        commands.adjudicate('owner',chain.cid,confirmed=True,expected_result_hash=review['expected_result_hash'],
            status=chosen[0],native_id=chosen[1],evidence='Operator selected only this delivery outcome')
        chain.store.set_sending('owner',True,member_id=review['member_id'])
    before=chain.snapshot()
    before_hash=commands.review('owner',chain.cid)['expected_result_hash']
    # A new envelope ID/arrival time is not a new complete native proof.
    # Root ruling: the first scope-valid native time *is* new information when
    # the old matching evidence lacked time; exact old ID+time remains a replay.
    chain.clock.tick(1)
    chain.apply(chain.echo())
    after=chain.snapshot()
    after_hash=commands.review('owner',chain.cid)['expected_result_hash']
    contradicts=proof!='old-complete-replay' and decision in ('sent-different','failed','cancelled')
    expected_state='UNKNOWN' if chosen is None or contradicts else chosen[0]
    assert after.command['state']==expected_state
    after_result=json.loads(after.command['result_json'])
    if chosen is not None:assert after_result['adjudication']['active'] is (not contradicts)
    if contradicts:
        assert after.member['send_allowed']==0
        assert after.member['control_version']>before.member['control_version']
        assert after.command['cancel_requested']==1
    else:
        assert after.member['send_allowed']==before.member['send_allowed']
        assert after.member['control_version']==before.member['control_version']
    if decision=='sent-same':
        assert native_sent_at(after.command)==chain.native_time
        assert after.quote['verified_sent'] and after.quote['sent_at']==chain.native_time
    else:
        assert native_sent_at(after.command) is None and not after.quote['verified_sent']
    assert after.command['native_id']=='native-A', 'Raw A association cannot silently become B'
    assert before.audits.items()<=after.audits.items()
    assert len(after.messages)==1 and chain.callback_calls==[chain.cid]
    if proof=='old-complete-replay':
        assert after_hash==before_hash, 'A changed envelope cannot invalidate review of the same complete proof'
    else:
        assert after_hash!=before_hash, 'New complete evidence must invalidate the old review version'
        if after.command['state']=='UNKNOWN':
            with pytest.raises(InvalidFact):
                commands.adjudicate('owner',chain.cid,confirmed=True,expected_result_hash=before_hash,
                    status='SENT',native_id='native-A',evidence='Stale review must not authorize this decision')
    chain.clock.tick(1)
    replay=chain.echo()
    chain.apply(replay);chain.apply(replay)
    replayed=chain.snapshot()
    assert commands.review('owner',chain.cid)['expected_result_hash']==after_hash
    assert replayed.command['state']==after.command['state']
    assert replayed.member['send_allowed']==after.member['send_allowed']
    assert replayed.member['control_version']==after.member['control_version']
    assert after.audits.items()<=replayed.audits.items()
    assert chain.callback_calls==[chain.cid]
