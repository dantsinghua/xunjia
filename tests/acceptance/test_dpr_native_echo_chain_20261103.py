"""Frozen QTrade/ledger/Codec to actual Inbox: no native IM or network sends."""
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.acceptance.test_remediation_backend_20261102 import setup,submit
from relay.protocol import Binding,Codec,envelope
from relay.qtrade_native_port import QTradeNativePort
from server.receiver_ledger import ReceiverLedger
from server.negotiation.runtime import Inbox,Dispatcher
from server.negotiation.engine import Engine
from server.negotiation.store import native_sent_at


@pytest.fixture
def chain(tmp_path):
    store,service,clock=setup(tmp_path/'chain')
    cid=submit(service)[0]['command_id'];row=service.commands_core.claim('owner',cid);assert row
    wire=Dispatcher(service,None)._wire('owner',row)
    binding=Binding('owner','account','workbench',b'0123456789abcdef',b'x'*32)
    ledger=ReceiverLedger(tmp_path/'receiver.db',binding,clock=clock)
    codec=Codec(binding,clock=clock);inbox=Inbox(service,None)
    clock.tick(1);native_time=clock();callback_calls=[]
    mapped=QTradeNativePort._result(SimpleNamespace(ok=True,code='DELIVERED',data={
        'ext_msg_id':'native-A','confirmed_by':'synthetic-native-readback','executed_at':native_time}))
    assert 'executed_at' not in mapped
    def synthetic_native(command):
        callback_calls.append(command['command_id'])
        return {**mapped,'executed_at':native_time}
    result=ledger.execute(wire,synthetic_native)
    assert result['status']=='sent' and 'executed_at' not in result
    clock.tick(2)
    receipt=envelope(binding,'receipt',result,message_id='receipt-'+cid,peer_id=wire['peer_id'],
        command_id=cid,content_hash=wire['content_hash'],control_version=wire['control_version'],
        created_at=clock(),expires_at=clock()+300)
    serial=[0]
    def echo(stamp=native_time,native='native-A'):
        serial[0]+=1
        payload={'event_id':'echo-'+str(serial[0]),'source_seq':serial[0],
            'peer_id':wire['peer_id'],'direction':'out','text':wire['text'],'ext_msg_id':native,
            'occurred_at':stamp,'source_command_id':cid}
        if native=='native-A':assert ledger.command_for_native(native,wire['peer_id'])==cid
        return envelope(binding,'event',payload,message_id=payload['event_id'],peer_id=wire['peer_id'],
                        created_at=clock(),expires_at=clock()+300)
    def apply(frame):return inbox.apply(binding,codec.unpack(codec.pack(frame)))
    def snapshot():
        command=service.commands_core.get('owner',cid)
        engine=Engine(service,None,None)
        with store.db.transaction(write=False) as tx:
            member=dict(store._member(tx,'owner',command['member_id']))
            context=engine._reply_context(tx,'owner',command['member_id'],
                service.commands_core._basis(tx,'owner',command['member_id'],False))
            audits={r['audit_id']:r['data_json'] for r in tx.execute(
                'SELECT audit_id,data_json FROM xj2_audit WHERE owner_id=? AND entity_id=?',('owner',cid)).fetchall()}
            messages=[dict(r) for r in tx.execute("SELECT * FROM xj2_message WHERE thread_id=? AND direction='out'",(command['thread_id'],)).fetchall()]
        return SimpleNamespace(command=command,member=member,quote=context['our_quote'],audits=audits,messages=messages)
    return SimpleNamespace(store=store,service=service,clock=clock,cid=cid,wire=wire,binding=binding,
        ledger=ledger,native_time=native_time,receipt=receipt,echo=echo,apply=apply,snapshot=snapshot,callback_calls=callback_calls)


@pytest.mark.parametrize('order',['receipt-first','echo-first'])
def test_frozen_collector_receipt_and_native_echo_converge_on_trusted_send_time(chain,order):
    first,second=(chain.receipt,chain.echo()) if order=='receipt-first' else (chain.echo(),chain.receipt)
    chain.apply(first);before=chain.snapshot()
    if order=='receipt-first':
        assert native_sent_at(before.command) is None and not before.quote['verified_sent']
    chain.clock.tick(1);chain.apply(second);after=chain.snapshot()
    assert native_sent_at(after.command)==chain.native_time
    assert after.quote['verified_sent'] is True and after.quote['sent_at']==chain.native_time
    assert len(after.messages)==1
    assert before.audits.items()<=after.audits.items()
    assert chain.callback_calls==[chain.cid]


def test_same_evidence_can_gain_time_once_without_rewriting_original_audit_or_unpausing(chain):
    chain.apply(chain.echo(None));before=chain.snapshot()
    assert native_sent_at(before.command) is None
    chain.store.set_sending('owner',False,member_id=before.member['member_id'])
    paused=chain.snapshot()
    chain.apply(chain.echo());filled=chain.snapshot()
    assert native_sent_at(filled.command)==chain.native_time
    assert filled.quote['sent_at']==chain.native_time
    assert before.audits.items()<=filled.audits.items()
    chain.clock.tick(1);chain.apply(chain.echo());chain.apply(chain.receipt)
    repeated=chain.snapshot()
    assert native_sent_at(repeated.command)==chain.native_time
    assert repeated.quote['sent_at']==chain.native_time and len(repeated.messages)==1
    assert repeated.member['send_allowed']==0
    assert repeated.member['control_version']==paused.member['control_version']
    assert chain.callback_calls==[chain.cid]


@pytest.mark.parametrize('stamp_kind',['before-command','future','missing'])
def test_echo_without_a_valid_native_time_cannot_create_effective_send_proof(chain,stamp_kind):
    chain.apply(chain.receipt)
    row=chain.snapshot().command
    stamp={'before-command':row['created_at']-1,'future':chain.clock()+100,'missing':None}[stamp_kind]
    chain.apply(chain.echo(stamp))
    observed=chain.snapshot()
    assert native_sent_at(observed.command) is None and not observed.quote['verified_sent']


def test_conflicting_trusted_echo_times_do_not_silently_choose_one(chain):
    chain.apply(chain.receipt);chain.apply(chain.echo())
    assert native_sent_at(chain.snapshot().command)==chain.native_time
    chain.clock.tick(1);chain.apply(chain.echo(chain.native_time+1))
    observed=chain.snapshot()
    assert native_sent_at(observed.command) is None and not observed.quote['verified_sent']
    assert observed.member['send_allowed']==0


def test_different_native_b_never_borrows_a_time_even_after_adjudication(chain):
    chain.apply(chain.receipt);chain.apply(chain.echo())
    chain.clock.tick(1);chain.apply(chain.echo(chain.native_time+1,'native-B'))
    commands=chain.service.commands_core;review=commands.review('owner',chain.cid)
    assert review['state']=='UNKNOWN'
    commands.adjudicate('owner',chain.cid,confirmed=True,expected_result_hash=review['expected_result_hash'],
        status='SENT',native_id='native-B',evidence='Selected B only; never authorize another send')
    observed=chain.snapshot()
    assert native_sent_at(observed.command) is None and not observed.quote['verified_sent']
    assert observed.member['send_allowed']==0


@pytest.mark.parametrize('adjudicated',['FAILED','CANCELLED'])
def test_new_same_id_sent_echo_cannot_be_hidden_as_time_only_after_negative_adjudication(chain,adjudicated):
    chain.apply(chain.receipt)
    commands=chain.service.commands_core
    commands.receipt('owner',chain.cid,account_uid='account',peer_uid='peer',
        content_hash=chain.wire['content_hash'],status='FAILED',evidence='independent-native-negative-result')
    review=commands.review('owner',chain.cid)
    commands.adjudicate('owner',chain.cid,confirmed=True,expected_result_hash=review['expected_result_hash'],
        status=adjudicated,evidence='Operator selected a negative terminal result')
    before=chain.snapshot()
    chain.store.set_sending('owner',True,member_id=before.member['member_id'])
    chain.apply(chain.echo())
    observed=chain.snapshot()
    assert observed.command['state']=='UNKNOWN', 'Fresh SENT evidence contradicts the negative adjudication'
    assert observed.member['send_allowed']==0
    assert native_sent_at(observed.command) is None
    assert before.audits.items()<=observed.audits.items()


@pytest.mark.parametrize('changed',['retired','context-epoch'])
def test_old_scope_native_echo_never_promotes_a_new_active_quote(chain,changed):
    chain.apply(chain.receipt)
    before=chain.snapshot()
    chain.store.set_sending('owner',False,member_id=before.member['member_id'])
    if changed=='retired':
        from server.fresh_state import clear_workspace
        with chain.store.write('owner') as tx:clear_workspace(tx,'owner',clock=chain.clock)
    else:
        chain.store.save_preferences('owner',{'context_epoch':1,'context_id':'replacement-context'})
    chain.apply(chain.echo())
    observed=chain.snapshot()
    assert not observed.quote['verified_sent'] and observed.member['send_allowed']==0
    assert before.audits.items()<=observed.audits.items()
    assert chain.callback_calls==[chain.cid]


@pytest.mark.parametrize('name,expected',[
    ('relay/qtrade_native_port.py','176ccb894ba7af259ea62760e1b08d85bdd51a26883df2cd940b72a2cd7e9bea'),
    ('server/receiver_ledger.py','226338e77cf37ae5db5cd64c4611ba2facec332f55849061f9ae23c79b5da4cc'),
    ('relay/protocol.py','7c2fca03db1951eb53163bb6a7d8df60ed56b7a7ea733ff940905942e7970444'),
])
def test_native_echo_compatibility_keeps_shared_collector_protocol_frozen(name,expected):
    root=Path(__file__).resolve().parents[2]
    # Source object of the 2.2.12 baseline specified by the Qidian contract.
    baseline = '1a248f23846b190b50b5342feb5013dcc06516f0'
    released_source = subprocess.check_output(
        ['git', 'show', f'{baseline}:{name}'], cwd=root, timeout=60,
    )
    assert hashlib.sha256(released_source).hexdigest() == expected
