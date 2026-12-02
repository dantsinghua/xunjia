"""Synthetic credential publication across spawned OS processes and cancellation."""
import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import socket
import threading

import pytest

from server import quote_credentials as credentials
from server.quote_control import QuoteControl


def identity(account):
    return {'account':account,'password':account+'-password','cookie':'sid='+account+'-session',
            'sid':account+'-session','device_id':account+'-device'}


def deny_network(*args, **kwargs):
    raise AssertionError('Real network forbidden in synthetic credential process')


def isolate_child():
    socket.socket.connect=deny_network
    socket.socket.connect_ex=deny_network
    socket.getaddrinfo=deny_network


def cas_child(directory, expected_revision, account, barrier, result,other_committed):
    isolate_child()
    barrier.wait(timeout=8)
    try:
        credentials.save_quote(identity(account),Path(directory),expected_revision=expected_revision)
        other_committed.set()
        result.send(('saved',account))
    except ValueError as exc:
        if getattr(exc,'code','')=='QUOTE_CREDENTIAL_BUSY':
            # An immediate busy rejection is valid; retry the SAME revision only
            # after the competing process proves its commit, so CAS is still tested.
            if not other_committed.wait(8):raise AssertionError('Competing credential commit did not finish')
            try:
                credentials.save_quote(identity(account),Path(directory),expected_revision=expected_revision)
                result.send(('unexpected-second-save',account));return
            except ValueError as retry:exc=retry
        result.send(('conflict' if 'QUOTE_CONFIG_CHANGED_RELOAD' in str(exc) else 'unexpected',account))
    finally: result.close()


def publication_child(directory, expected_revision, phase, interruption, cutpoint='account.txt',new_values=None):
    isolate_child()
    directory=Path(directory)
    original_replace=os.replace
    def replace(source,destination,*args,**kwargs):
        target=Path(destination)
        selected=target.parent==directory and target.name==cutpoint
        if cutpoint=='COMMITTED' and target.name=='credential-transaction.json':
            selected=json.loads(Path(source).read_text()).get('phase')=='COMMITTED'
        if cutpoint=='revision' and target.name=='credential-revision.json':selected=True
        if selected:
            if phase=='after': original_replace(source,destination,*args,**kwargs)
            if interruption=='crash': os._exit(81)
            raise OSError('synthetic publication interruption')
        return original_replace(source,destination,*args,**kwargs)
    os.replace=replace
    try:
        credentials.save_quote(new_values or identity('synthetic-new'),directory,expected_revision=expected_revision)
    except OSError:
        raise SystemExit(82)
    raise SystemExit(83)


def join_owned(process):
    process.join(10)
    if process.is_alive():
        process.terminate(); process.join(5)
        pytest.fail('Owned synthetic credential process did not reach its bounded stop')


def test_spawned_processes_using_same_revision_have_exactly_one_complete_winner(tmp_path):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    old_revision=credentials.public_view(tmp_path)['revision']
    context=multiprocessing.get_context('spawn')
    barrier=context.Barrier(3)
    other_committed=context.Event()
    processes=[]; channels=[]
    try:
        for account in ('synthetic-one','synthetic-two'):
            receive,send=context.Pipe(duplex=False)
            process=context.Process(target=cas_child,args=(str(tmp_path),old_revision,account,barrier,send,other_committed))
            process.start(); send.close()
            processes.append(process); channels.append(receive)
        barrier.wait(timeout=8)
        for process in processes:
            join_owned(process)
            assert process.exitcode==0
        assert all(channel.poll(1) for channel in channels)
        outcomes=[channel.recv() for channel in channels]
        assert sorted(result for result,_ in outcomes)==['conflict','saved']
        winner=next(account for result,account in outcomes if result=='saved')
        assert credentials.snapshot(tmp_path)==identity(winner)
        assert credentials.public_view(tmp_path)['revision']!=old_revision
    finally:
        for process in processes:
            if process.is_alive(): process.terminate(); process.join(5)
        for channel in channels: channel.close()


@pytest.mark.parametrize('phase',['before','after'])
@pytest.mark.parametrize('interruption',['error','crash'])
@pytest.mark.parametrize('cutpoint',['account.txt','sid.txt','cookie.txt','device_id.txt','password.txt','COMMITTED','revision'])
def test_transaction_boundary_recovers_whole_old_or_whole_new_identity(tmp_path,phase,interruption,cutpoint):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    before={name:(tmp_path/name).read_bytes() for name in ('account.txt','sid.txt','cookie.txt','device_id.txt','password.txt')}
    old_revision=credentials.public_view(tmp_path)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(tmp_path),old_revision,phase,interruption,cutpoint))
    process.start(); join_owned(process)
    assert process.exitcode==(81 if interruption=='crash' else 82)
    # Until COMMITTED is published all partial field writes must roll back.
    # Afterwards recovery completes the whole new identity and its revision.
    expected='synthetic-new' if cutpoint=='revision' or cutpoint=='COMMITTED' and phase=='after' else 'synthetic-old'
    with pytest.raises(ValueError,match='RECOVERY_REQUIRED'): credentials.snapshot(tmp_path)
    credentials.recover_for_deployment(tmp_path)
    assert credentials.snapshot(tmp_path)==identity(expected)
    published_revision=credentials.public_view(tmp_path)['revision']
    if expected=='synthetic-old':
        assert {name:(tmp_path/name).read_bytes() for name in before}==before
        assert published_revision==old_revision
    else: assert published_revision!=old_revision
    # A fresh process's abandoned temp file cannot poison the next atomic save.
    credentials.save_quote(identity('synthetic-retry'),tmp_path,expected_revision=published_revision)
    assert credentials.snapshot(tmp_path)==identity('synthetic-retry')


@pytest.mark.parametrize('operation',['snapshot','save','deployment-recovery'])
def test_retired_candidate_json_is_inert_and_preserved(tmp_path,operation):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    candidate=tmp_path/'credentials.json'
    candidate.write_text(json.dumps({'values':identity('synthetic-foreign'),'revision':'f'*32}))
    candidate.chmod(0o600)
    before={p.name:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    orphan=candidate.read_bytes()
    if operation=='snapshot':credentials.snapshot(tmp_path)
    elif operation=='save':credentials.save_quote(identity('synthetic-new'),tmp_path)
    else:credentials.recover_for_deployment(tmp_path)
    if operation == "save":
        assert credentials.snapshot(tmp_path)==identity('synthetic-new')
    else:
        assert {p.name:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}==before
    assert candidate.read_bytes()==orphan


@pytest.mark.parametrize('tamper',['third-value','journal-directory','permissions','symlink'])
def test_pending_transaction_cannot_overwrite_foreign_value_or_unsafe_path(tmp_path,tamper):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    revision=credentials.public_view(tmp_path)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(tmp_path),revision,'after','crash','account.txt'))
    process.start();join_owned(process);assert process.exitcode==81
    runtime=credentials.resolve_runtime_directory(tmp_path)
    journal=runtime/'credential-transaction.json'
    if tamper=='third-value':(tmp_path/'cookie.txt').write_text('synthetic third-party value')
    elif tamper=='journal-directory':
        record=json.loads(journal.read_text());record['directory']=str(tmp_path/'foreign-directory')
        journal.write_text(json.dumps(record))
    elif tamper=='permissions':(tmp_path/'account.txt').chmod(0o644)
    else:
        (tmp_path/'cookie.txt').unlink();(tmp_path/'cookie.txt').symlink_to(tmp_path/'account.txt')
    before={p.name:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    journal_before=journal.read_bytes()
    with pytest.raises(ValueError):credentials.recover_for_deployment(tmp_path)
    assert {p.name:p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}==before
    assert journal.read_bytes()==journal_before


@pytest.mark.parametrize('candidate_identity',['synthetic-old','synthetic-new'])
def test_pending_transaction_recovers_atomically_with_inert_candidate_json(tmp_path,candidate_identity):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    revision=credentials.public_view(tmp_path)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(tmp_path),revision,'after','crash','account.txt'))
    process.start();join_owned(process);assert process.exitcode==81
    candidate=tmp_path/'credentials.json'
    candidate.write_text(json.dumps({'values':identity(candidate_identity),'revision':'a'*32}));candidate.chmod(0o600)
    runtime=credentials.resolve_runtime_directory(tmp_path)
    orphan = candidate.read_bytes()
    journal = runtime / 'credential-transaction.json'
    assert json.loads(journal.read_bytes())['phase'] == 'PREPARED'
    with pytest.raises(ValueError, match='QUOTE_CREDENTIAL_RECOVERY_REQUIRED'):
        credentials.snapshot(tmp_path)
    recovery = credentials.recover_for_deployment(tmp_path)
    assert recovery['recovered'] and recovery['phase'] == 'PREPARED'
    assert credentials.snapshot(tmp_path) == identity('synthetic-old') and credentials.public_view(tmp_path)['revision'] == revision
    assert candidate.read_bytes() == orphan and not journal.exists()
    assert credentials.recover_for_deployment(tmp_path)['recovered'] is False


def test_large_valid_credential_transaction_remains_recoverable_after_process_exit(tmp_path):
    old={**identity('synthetic-old'),'cookie':'sid=synthetic-old-session; padding='+'x'*32000}
    new={**identity('synthetic-new'),'cookie':'sid=synthetic-new-session; padding='+'y'*32000}
    credentials.save_quote(old,tmp_path);revision=credentials.public_view(tmp_path)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(tmp_path),revision,'after','crash','account.txt',new))
    process.start();join_owned(process);assert process.exitcode==81
    runtime=credentials.resolve_runtime_directory(tmp_path)
    assert (runtime/'credential-transaction.json').stat().st_size>65536
    # An unrelated retired file cannot block recovery of a current authenticated transaction.
    orphan=tmp_path/'credentials.json'
    orphan.write_bytes(b'{"retired":true}')
    orphan.chmod(0o600)
    credentials.recover_for_deployment(tmp_path)
    assert orphan.read_bytes()==b'{"retired":true}'
    assert credentials.snapshot(tmp_path)==old
    assert credentials.public_view(tmp_path)['revision']==revision


@pytest.mark.parametrize('interruption',['error','crash'])
def test_legacy_whitespace_padded_five_fields_restore_exact_bytes_revision_and_allow_resave(tmp_path,interruption):
    from tests.acceptance.test_fix9_credentials_upgrade_20261104 import LEGACY,load_credentials
    old=identity('synthetic-old')
    for key,value in old.items():
        path=tmp_path/(key+'.txt')
        path.write_bytes(value.encode()+b' '*60000);path.chmod(0o600)
    legacy=load_credentials(LEGACY)
    assert legacy.snapshot(tmp_path)==old
    assert credentials.snapshot(tmp_path)==old
    original={p.name:p.read_bytes() for p in tmp_path.glob('*.txt')}
    revision=credentials.public_view(tmp_path)['revision']
    process=multiprocessing.get_context('spawn').Process(target=publication_child,
        args=(str(tmp_path),revision,'after',interruption,'account.txt'))
    process.start();join_owned(process)
    assert process.exitcode==(82 if interruption=='error' else 81)
    journal=credentials.resolve_runtime_directory(tmp_path)/'credential-transaction.json'
    assert journal.stat().st_size>262144, 'Actual admitted legacy bytes must generate the large journal'
    credentials.recover_for_deployment(tmp_path)
    assert {p.name:p.read_bytes() for p in tmp_path.glob('*.txt')}==original
    assert credentials.public_view(tmp_path)['revision']==revision
    assert credentials.snapshot(tmp_path)==old
    credentials.save_quote(identity('synthetic-retry'),tmp_path,expected_revision=revision)
    assert credentials.snapshot(tmp_path)==legacy.snapshot(tmp_path)==identity('synthetic-retry')


@pytest.mark.parametrize('cancellations',[1,2])
def test_cancelled_login_keeps_directory_locked_until_actual_thread_finishes(tmp_path,cancellations):
    credentials.save_quote(identity('synthetic-old'),tmp_path)
    entered=threading.Event(); release=threading.Event(); finished=threading.Event()
    def slow_login(account,password):
        entered.set()
        try:
            if not release.wait(8): raise AssertionError('Synthetic login release was not signaled')
            return {'cookie':'sid='+account+'-session','sid':account+'-session'}
        finally: finished.set()
    def other_login(account,password):
        return {'cookie':'sid='+account+'-session','sid':account+'-session'}
    async def yield_turn():
        reached=asyncio.Event()
        asyncio.get_running_loop().call_soon(reached.set)
        await reached.wait()
    async def run():
        first=QuoteControl(directory=tmp_path,login=slow_login)
        second=QuoteControl(directory=tmp_path,login=other_login)
        revision=credentials.public_view(tmp_path)['revision']
        task=asyncio.create_task(first.save('A',{'account':'synthetic-cancelled','password':'synthetic-cancelled-password',
                                                'expected_revision':revision}))
        try:
            assert await asyncio.to_thread(entered.wait,3)
            for _ in range(cancellations):
                task.cancel(); await yield_turn()
            assert not finished.is_set(), 'The synthetic background login is still blocked'
            with pytest.raises(ValueError,match='占用'):
                await second.save('B',{'account':'synthetic-other','password':'synthetic-other-password',
                                       'expected_revision':revision})
            assert credentials.snapshot(tmp_path)==identity('synthetic-old')
        finally:
            release.set()
            await asyncio.gather(task,return_exceptions=True)
            assert await asyncio.to_thread(finished.wait,3)
        assert task.cancelled()
        assert credentials.snapshot(tmp_path)==identity('synthetic-old')
        accepted=await second.save('B',{'account':'synthetic-other','password':'synthetic-other-password',
                                       'expected_revision':revision})
        assert accepted['account']=='synthetic-other'
    asyncio.run(asyncio.wait_for(run(),12))
