"""Late old-owner delivery evidence must revoke current physical-peer authority."""
import json
from contextlib import contextmanager
from threading import RLock
from types import SimpleNamespace

import pytest

from tests.acceptance.test_remediation_backend_20261102 import setup, submit, receipt
from server.institution_selection import InstitutionSelection
from server.negotiation.prices import InvalidFact
from tests.negotiation_support import command_basis


def handoff(store, service, clock, initial='SENT', *, include_selection=False):
    commands=service.commands_core
    old=submit(service)[0]['command_id'];assert commands.claim('owner',old)
    receipt(service,old,initial,'private-old-native-evidence','native-A' if initial=='SENT' else None,occurred_at=clock())
    class Runtime:
        configured=True
        _lock=RLock()
        from server.institution_runtime import InstitutionRuntime
        _credential_tags = staticmethod(InstitutionRuntime._credential_tags)
        config = {'base_url': 'https://workspace-fixture.invalid'}
        keys=SimpleNamespace(institution_id='isolated-institution', sign_key=b'test-only-wire-key'.ljust(32, b'0'))
        directory=SimpleNamespace(
            account=lambda wb,uid:{'channel':'qidian','account_id':'slot-'+uid,'capabilities':['negotiation-v22-watermark']},
            contacts=lambda wb,uid,owner:{'updated_at':clock(),'contacts':[]})
        def availability(self,wb,uid):return {'ready':True}
        def online(self,wb,uid):return True
        def current_adapter(self,owner):return None
        def adapter(self,owner,wb,uid,preferences):
            return SimpleNamespace(context_ready=True,binding=SimpleNamespace(owner_user_id=owner,account_uid=uid,workbench_id=wb))
        def request_context(self,adapter):pass
    selection=InstitutionSelection(store,SimpleNamespace(adapters={}),Runtime())
    selection.select('owner',{'workbench_id':'workbench','account_uid':'account2','expected_version':1})
    selection.select('new-owner',{'workbench_id':'workbench','account_uid':'account','expected_version':0})
    store.save_preferences('new-owner',{'context_ready':True})
    new=service.send_direct('new-owner','new-request',[dict(code='SYN-A',name='Synthetic',our_side='BUY',
        volume_wan='1000',opening_yield_pct='3.2',limit_yield_pct='3.1',step_bp='1',peer_ids=['peer'])])['commands'][0]['command_id']
    return (old,new,selection) if include_selection else (old,new)


def current_scope(store, commands, new):
    row=commands.get('new-owner',new)
    with store.db.transaction(write=False) as tx:member=dict(store._member(tx,'new-owner',row['member_id']))
    return row,member


@pytest.mark.parametrize('transition',['late-conflict-adjudicated','retired-terminal'])
def test_late_old_scope_resolution_never_restores_new_owner_permission(tmp_path,transition):
    store,service,clock=setup(tmp_path/'handoff')
    commands=service.commands_core
    old,new=handoff(store,service,clock,'SENT' if transition=='late-conflict-adjudicated' else 'UNKNOWN')
    if transition=='late-conflict-adjudicated':
        assert commands.claim('new-owner',new)
        assert commands.execution_permission('new-owner',new)
        receipt(service,old,'FAILED','late-private-old-conflict')
        assert commands.get('owner',old)['state']=='UNKNOWN'
    else:
        assert commands.claim('new-owner',new) is None
        receipt(service,old,'SENT','old-native-finished','native-A',occurred_at=clock())
    row,member=current_scope(store,commands,new)
    assert member['send_allowed']==0, 'Current owner must remain durably paused after old evidence settles'
    assert row['cancel_requested'] or row['state']=='CANCELLED', 'Previously granted execution authority must be revoked'
    assert not commands.execution_permission('new-owner',new)
    if transition=='late-conflict-adjudicated':
        review=commands.review('owner',old)
        commands.adjudicate('owner',old,confirmed=True,expected_result_hash=review['expected_result_hash'],
            status='SENT',native_id='native-A',evidence='Old-owner decision authorizes no new-owner send')
    row,member=current_scope(store,commands,new)
    assert member['send_allowed']==0 and not commands.execution_permission('new-owner',new)
    assert all(item['command_id']!=old for item in commands.unresolved('new-owner'))
    assert 'private-old-native-evidence' not in row['result_json'] and old not in row['result_json']
    with store.db.transaction(write=False) as tx:
        visible_audit=tx.execute("SELECT data_json FROM xj2_audit WHERE owner_id='new-owner' AND kind='physical_delivery_pause'").fetchall()
    assert visible_audit and all(json.loads(item['data_json'])=={'code':'PHYSICAL_DELIVERY_REVIEW_REQUIRED'} for item in visible_audit)
    with pytest.raises(InvalidFact):commands.get('new-owner',old)
    if row['state']=='PENDING':
        commands.receipt('new-owner',new,account_uid='account',peer_uid='peer',content_hash=row['content_hash'],
                         status='CANCELLED',evidence='Current owner verified this synthetic command never executed')
    assert not commands.execution_permission('new-owner',new)
    store.set_sending('new-owner',True,member_id=member['member_id'])
    fresh=commands.propose('new-owner',member['member_id'],basis=command_basis(commands, 'new-owner',member['member_id']),
        request_id='explicit-new-authorization',proposal=json.loads(row['body_json']),validator=lambda body:body,expires_at=clock()+120)
    assert fresh['state']=='QUEUED',fresh
    assert commands.claim('new-owner',fresh['command_id'])
    assert commands.execution_permission('new-owner',fresh['command_id'])
    assert not commands.execution_permission('new-owner',new), 'Explicit recovery must not revive the old command'
    restored_control=current_scope(store,commands,fresh['command_id'])[1]['control_version']
    receipt(service,old,'SENT','consistent-later-native-evidence','native-A',occurred_at=clock())
    receipt(service,old,'SENT','consistent-later-native-evidence','native-A',occurred_at=clock())
    assert commands.execution_permission('new-owner',fresh['command_id']), 'Same known terminal proof must not revoke a later explicit authorization again'
    assert current_scope(store,commands,fresh['command_id'])[1]['control_version']==restored_control


def third_owner_handover_race(store,service,clock,monkeypatch):
    commands=service.commands_core
    old,new,selection=handoff(store,service,clock,include_selection=True)
    original=store.write_related
    observed=[];third={}
    @contextmanager
    def change_owner_before_locks(owner,related=()):
        if owner=='owner':
            observed.append(set(related))
            if not third:
                selection.select('new-owner',{'workbench_id':'workbench','account_uid':'account3','expected_version':1})
                selection.select('third-owner',{'workbench_id':'workbench','account_uid':'account','expected_version':0})
                store.save_preferences('third-owner',{'context_ready':True})
                command=service.send_direct('third-owner','third-request',[dict(code='SYN-A',name='Synthetic',
                    our_side='BUY',volume_wan='1000',opening_yield_pct='3.2',limit_yield_pct='3.1',
                    step_bp='1',peer_ids=['peer'])])['commands'][0]['command_id']
                assert commands.claim('third-owner',command)
                third['command']=command
                with store.db.transaction(write=False) as tx:
                    third['b_projection']=tx.execute("SELECT projection_version FROM xj2_owner WHERE owner_id='new-owner'").fetchone()['projection_version']
        with original(owner,related) as tx:yield tx
    with store.db.transaction(write=False) as tx:
        before=tx.execute("SELECT COUNT(*) n FROM xj2_audit WHERE entity_id=? AND kind='native_receipt'",(old,)).fetchone()['n']
    monkeypatch.setattr(store,'write_related',change_owner_before_locks)
    assert receipt(service,old,'FAILED','late-after-third-owner-handover')=='UNKNOWN'
    monkeypatch.setattr(store,'write_related',original)
    assert observed==[{'new-owner'},{'third-owner'}],observed
    row=commands.get('third-owner',third['command'])
    with store.db.transaction(write=False) as tx:
        assert store._member(tx,'third-owner',row['member_id'])['send_allowed']==0
        assert tx.execute("SELECT projection_version FROM xj2_owner WHERE owner_id='new-owner'").fetchone()['projection_version']==third['b_projection']
        assert tx.execute("SELECT COUNT(*) n FROM xj2_audit WHERE entity_id=? AND kind='native_receipt'",(old,)).fetchone()['n']==before+1
    assert row['cancel_requested'] and not commands.execution_permission('third-owner',third['command'])
    assert old not in row['result_json'] and 'late-after-third-owner-handover' not in row['result_json']


def test_third_owner_handover_retries_whole_transaction_without_losing_pause(tmp_path,monkeypatch):
    store,service,clock=setup(tmp_path/'third-owner')
    third_owner_handover_race(store,service,clock,monkeypatch)
