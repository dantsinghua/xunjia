"""Legacy startup must see a recovered whole identity, with owned recovery proof."""
import json
import multiprocessing

import pytest

from deploy import upgrade_recovery
from server import quote_credentials as credentials
from tests.acceptance.test_fix9_credential_atomicity_20261104 import identity,publication_child,join_owned
from tests.acceptance.test_fix9_credentials_upgrade_20261104 import load_credentials,LEGACY
from tests.acceptance.test_upgrade_recovery_20261030 import installed as recovery_site,transaction,JOB,OTHER_JOB
from tests.release.test_deployment_contract import dm


def pending_identity(case):
    directory=case.prefix/'config/innodealing'
    credentials.save_quote(identity('synthetic-old'),directory)
    revision=credentials.public_view(directory)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(directory),revision,'after','crash','account.txt'))
    process.start();join_owned(process);assert process.exitcode==81
    return directory


@pytest.mark.parametrize('operation',['restore','rollback','install'])
def test_old_service_start_waits_for_pending_identity_recovery(recovery_site,operation):
    case=recovery_site;directory=pending_identity(case)
    legacy=load_credentials(LEGACY)
    observed=[];original_start=case.service.start
    def start():
        observed.append(legacy.snapshot(directory))
        assert observed[-1]==identity('synthetic-old'), 'An old executable must never start with a partially replaced identity'
        original_start()
    case.service.start=start
    if operation=='restore':
        _,_,txn=transaction(case)
        with case.manager.lock():case.manager.restore(txn)
    elif operation=='rollback':
        transaction(case,phase='ABORTED')
        case.manager.rollback()
    else:case.manager.install()
    assert observed==[identity('synthetic-old')]
    assert credentials.snapshot(directory)==identity('synthetic-old')


@pytest.mark.parametrize('operation',['restore','rollback','install'])
def test_unrecoverable_third_value_prevents_every_old_service_start(recovery_site,operation):
    case=recovery_site;directory=pending_identity(case)
    (directory/'cookie.txt').write_text('synthetic unrelated third-party value')
    starts=[];original_start=case.service.start
    def start():starts.append(True);original_start()
    case.service.start=start
    if operation=='restore':
        _,_,txn=transaction(case)
        def run():
            with case.manager.lock():case.manager.restore(txn)
    elif operation=='rollback':
        transaction(case,phase='ABORTED');run=case.manager.rollback
    else:run=case.manager.install
    with pytest.raises(dm.DeployError):run()
    assert starts==[], 'Recovery ambiguity must preserve the journal and prevent old startup'
    assert (directory/'cookie.txt').read_text()=='synthetic unrelated third-party value'


@pytest.mark.parametrize('change',['session','account','password','other-config','session-permissions','session-symlink'])
def test_completed_owned_same_boot_reconciliation_is_read_only_after_later_config_changes(recovery_site,monkeypatch,change):
    case=recovery_site;directory=case.prefix/'config/innodealing'
    legacy=load_credentials(LEGACY)
    legacy.save_quote(identity('synthetic-old'),directory)
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    _,path,txn=transaction(case)
    original_start=case.service.start
    def start():
        original_start()
        # Execute the actual old module's save, as an old service relogin does.
        legacy.save_quote({'cookie':'sid=synthetic-refreshed','sid':'synthetic-refreshed',
                           'device_id':'synthetic-refreshed-device'},directory)
    case.service.start=start
    with case.manager.lock():case.manager.restore(txn)
    assert json.loads(path.read_text())['phase'] in dm.TERMINAL
    if change=='account':legacy.save_quote({'account':'synthetic-other'},directory)
    elif change=='password':legacy.save_quote({'password':'synthetic-other-password'},directory)
    elif change=='other-config':(case.prefix/'config/third-party.txt').write_text('synthetic operator edit')
    elif change=='session-permissions':(directory/'cookie.txt').chmod(0o644)
    elif change=='session-symlink':
        foreign=case.prefix/'state/foreign-session';foreign.write_text('synthetic unrelated content')
        (directory/'cookie.txt').unlink();(directory/'cookie.txt').symlink_to(foreign)
    case.service.calls.clear()
    before=dm.config_fingerprint(case.prefix)
    def forbidden_write(*args,**kwargs):pytest.fail('Completed-restoration reconciliation must not publish any write')
    monkeypatch.setattr(dm,'atomic_json',forbidden_write)
    result=upgrade_recovery.recover_job(case.prefix,JOB,baseline)
    assert result=={'rollback':'restored','health':'ready','previous_build':baseline['build_id']}
    assert not {'stop','start'}.intersection(case.service.calls)
    assert dm.config_fingerprint(case.prefix)==before
    assert case.manager.current()==case.original


@pytest.mark.parametrize('condition',['inactive','without-proof','needs-restore'])
@pytest.mark.parametrize('change',['account','password','other-config'])
def test_new_recovery_action_always_refuses_operator_config_change(recovery_site,condition,change):
    case=recovery_site;directory=case.prefix/'config/innodealing'
    legacy=load_credentials(LEGACY);legacy.save_quote(identity('synthetic-old'),directory)
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    if condition!='without-proof':
        _,_,txn=transaction(case)
        if condition=='inactive':
            with case.manager.lock():case.manager.restore(txn)
            case.service.running=False
    if change=='account':legacy.save_quote({'account':'synthetic-other'},directory)
    elif change=='password':legacy.save_quote({'password':'synthetic-other-password'},directory)
    else:(case.prefix/'config/operator-edit.txt').write_text('synthetic operator edit')
    before=dm.config_fingerprint(case.prefix);current=case.manager.current();case.service.calls.clear()
    with pytest.raises(dm.DeployError,match='RECOVERY_CONFIG_CHANGED'):
        upgrade_recovery.recover_job(case.prefix,JOB,baseline)
    assert dm.config_fingerprint(case.prefix)==before
    assert case.manager.current()==current
    assert not {'stop','start'}.intersection(case.service.calls)


def test_completed_restore_receipt_does_not_authorize_a_different_running_boot(recovery_site):
    case=recovery_site;directory=case.prefix/'config/innodealing'
    legacy=load_credentials(LEGACY);legacy.save_quote(identity('synthetic-old'),directory)
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    _,_,txn=transaction(case)
    with case.manager.lock():case.manager.restore(txn)
    legacy.save_quote({'cookie':'sid=synthetic-refreshed','sid':'synthetic-refreshed'},directory)
    case.service.boot='synthetic-different-process-boot'
    with pytest.raises(dm.DeployError,match='RECOVERY_RESTORED_PROCESS_CHANGED'):
        upgrade_recovery.recover_job(case.prefix,JOB,baseline)


@pytest.mark.parametrize('proof',['missing','wrong-job'])
def test_legacy_session_change_without_owned_completed_restore_proof_is_rejected(recovery_site,proof):
    case=recovery_site;directory=case.prefix/'config/innodealing'
    legacy=load_credentials(LEGACY);legacy.save_quote(identity('synthetic-old'),directory)
    baseline=upgrade_recovery.snapshot_baseline(case.prefix)
    if proof=='wrong-job':
        _,_,txn=transaction(case,owner=OTHER_JOB)
        with case.manager.lock():case.manager.restore(txn)
    legacy.save_quote({'cookie':'sid=synthetic-unproven','sid':'synthetic-unproven'},directory)
    with pytest.raises(dm.DeployError):upgrade_recovery.recover_job(case.prefix,JOB,baseline)
