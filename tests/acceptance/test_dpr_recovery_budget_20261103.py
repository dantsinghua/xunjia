"""Persisted interrupted recovery cannot bypass its automatic attempt budget."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.acceptance.test_remote_upgrade_20261030 import (
    installation, signing, job, private_file, DownloadGateway, worker_gateway,
)
from server.upgrade_control import UpgradeControl
from deploy import remote_upgrade as worker, upgrade_supervisor as supervisor


def test_interrupted_recovery_is_bounded_and_same_job_manual_recovery_survives(installation, monkeypatch):
    identity = job(installation, 'installing')
    stage = installation.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(installation.baseline))
    baseline = (stage / 'baseline.json').read_bytes()
    quiet = [True]
    units, stops, attempts = [], [], []
    def status(unit):
        units.append(unit)
        return {'Id': unit, 'LoadState': 'not-found'}
    monkeypatch.setattr(supervisor, 'unit_status', status)
    monkeypatch.setattr(supervisor, 'unit_quiescent', lambda *args: quiet[0])
    monkeypatch.setattr(worker, 'stop_installer', lambda unit, prefix: stops.append((unit, prefix)))
    gateway = DownloadGateway(b'never-download')
    worker_gateway(monkeypatch, gateway)
    interrupt = [True]
    def recover(*args,on_admitted=None):
        if on_admitted is not None:on_admitted()
        attempts.append(args)
        if interrupt[0]: raise KeyboardInterrupt('isolated recovery process interruption')
        return {'rollback': 'restored', 'health': 'ready', 'previous_build': 'b' * 64}
    monkeypatch.setattr(worker, 'recover_job', recover)
    for _ in range(5):
        try: UpgradeControl(installation.prefix).resume()
        except KeyboardInterrupt: pass
    assert len(attempts) == 3, 'Persisted interruptions must consume the same three-attempt budget'
    saved = installation.store.get('recovery:' + identity)
    assert saved['attempts'] == 3
    assert UpgradeControl(installation.prefix).status('operator')['job']['can_recover'] is True
    quiet[0] = False
    with pytest.raises(ValueError,match='UPGRADE_RECOVERY_BUSY'):
        UpgradeControl(installation.prefix).recover('operator',identity)
    assert len(attempts) == 3 and len(stops) == 3
    quiet[0] = True
    interrupt[0] = False
    UpgradeControl(installation.prefix).recover('operator',identity)
    assert len(attempts)==3 and len(stops)==3
    assert installation.store.get('recovery:'+identity)['manual_request']['state']=='pending'
    UpgradeControl(installation.prefix).resume()
    assert len(attempts) == 4
    assert installation.store.latest()['id'] == identity
    assert installation.store.latest()['state'] == 'failed'
    assert (stage / 'baseline.json').read_bytes() == baseline
    assert gateway.downloads == 0
    assert set(units) == {'xunjia-upgrade-' + identity + '.service','xunjia-upgrade-apply-' + identity + '.service'}
    assert all(unit == 'xunjia-upgrade-apply-' + identity + '.service'
               and prefix == installation.prefix for unit, prefix in stops)


def test_process_exit_during_recovery_cannot_reset_persisted_budget(installation):
    identity = job(installation, 'installing')
    stage = installation.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(installation.baseline))
    attempts = installation.prefix / 'owned-recovery-attempts'
    script = '''import os,socket,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
def no_network(*args,**kwargs):raise AssertionError('REAL_NETWORK_FORBIDDEN')
socket.socket.connect=no_network
from deploy import remote_upgrade as worker,upgrade_supervisor as supervisor
from server.upgrade_control import UpgradeControl
from relay import file_gateway_connection
file_gateway_connection.connection_client=no_network
supervisor.unit_status=lambda unit:{'Id':unit,'LoadState':'not-found'}
supervisor.unit_quiescent=lambda *args:True
worker.stop_installer=lambda *args:None
def terminate(*args):
    with Path(sys.argv[3]).open('a') as stream:
        stream.write(str(os.getpid())+'\\n');stream.flush();os.fsync(stream.fileno())
    os._exit(73)
worker.recover_job=terminate
UpgradeControl(sys.argv[2]).resume()
'''
    root = Path(__file__).resolve().parents[2]
    exits = []
    for _ in range(5):
        result = subprocess.run([sys.executable, '-I', '-B', '-c', script,
            str(root), str(installation.prefix), str(attempts)],
            capture_output=True, text=True, timeout=30)
        assert result.returncode in (0, 73), result.stderr
        exits.append(result.returncode)
    assert exits == [73, 73, 73, 0, 0]
    assert len(attempts.read_text().splitlines()) == 3
    assert installation.store.get('recovery:' + identity)['attempts'] == 3
    assert UpgradeControl(installation.prefix).status('operator')['job']['can_recover'] is True


@pytest.mark.parametrize('state', ['installing', 'unknown'])
def test_legacy_running_recovery_claim_keeps_budget_and_requires_quiescence(installation, monkeypatch, state):
    identity = job(installation, state)
    stage = installation.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(installation.baseline))
    installation.store.set('recovery:' + identity, {'attempts': 3, 'state': 'running'})
    quiet = [False]
    attempts = []
    monkeypatch.setattr(supervisor, 'unit_status', lambda unit: {'Id': unit, 'LoadState': 'not-found'})
    monkeypatch.setattr(supervisor, 'unit_quiescent', lambda *args: quiet[0])
    monkeypatch.setattr(worker, 'stop_installer', lambda *args: None)
    def recover(*args,on_admitted=None):
        if on_admitted is not None:on_admitted()
        attempts.append(args)
        return {'rollback': 'restored', 'health': 'ready', 'previous_build': 'b' * 64}
    monkeypatch.setattr(worker, 'recover_job', recover)
    gateway = DownloadGateway(b'never-download')
    worker_gateway(monkeypatch, gateway)
    UpgradeControl(installation.prefix).resume()
    assert not attempts
    assert installation.store.get('recovery:' + identity) == {'attempts': 3, 'state': 'running'}
    quiet[0] = True
    for _ in range(3): UpgradeControl(installation.prefix).resume()
    assert not attempts
    assert installation.store.get('recovery:' + identity)['attempts'] == 3
    assert UpgradeControl(installation.prefix).status('operator')['job']['can_recover'] is True
    UpgradeControl(installation.prefix).recover('operator', identity)
    assert not attempts and installation.store.get('recovery:'+identity)['attempts']==3
    assert installation.store.get('recovery:'+identity)['manual_request']['state']=='pending'
    UpgradeControl(installation.prefix).resume()
    assert len(attempts) == 1 and installation.store.latest()['id'] == identity
    assert installation.store.latest()['state'] == 'failed'
    assert gateway.downloads == 0
