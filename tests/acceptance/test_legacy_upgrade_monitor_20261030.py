"""First 5eab page upgrade monitor; real journals/state, isolated OS boundaries."""
import json
import sys

import pytest

from tests.acceptance.test_upgrade_recovery_20261030 import TARGET, JOB, installed, no_external_operations
from tests.release.test_deployment_contract import FastManager, bundle, manifest, write


def test_manager_persists_first_page_job_identity_in_real_install_journal(installed, monkeypatch, tmp_path):
    source = bundle(tmp_path, TARGET)
    write(source / 'app/VERSION.json', json.dumps({'build_id': TARGET})); manifest(source)
    monkeypatch.setenv('XUNJIA_UPGRADE_JOB_ID', JOB)
    manager = FastManager(source, installed.prefix, installed.service, timeout=0, poll=0)
    result = manager.install()
    journal = json.loads(manager.txn_path(result['release_id']).read_text())
    assert journal['upgrade_job'] == JOB and journal['phase'] == 'COMMITTED'
    assert journal['previous'] == str(installed.original)

def test_retired_worker_and_log_launchers_have_no_importable_entry():
    from importlib.util import find_spec
    for module in ("deploy.upgrade_monitor","deploy.upgrade_log_return"):
        assert find_spec(module) is None


def test_unmanaged_capsule_in_job_stage_is_rejected_before_materialization(tmp_path,monkeypatch):
    from deploy import incremental
    import sys
    prefix=tmp_path/"site"
    stage=prefix/"state/upgrade/jobs"/("a"*32)
    stage.mkdir(parents=True)
    called=[]
    monkeypatch.setattr(incremental,"__file__",str(stage/"upgrade.py"))
    monkeypatch.setattr(incremental,"checked_capsule",lambda: {})
    monkeypatch.setattr(incremental,"require_execution_environment",lambda meta:None)
    monkeypatch.setattr(incremental,"prepare_automatic",lambda *args:called.append(args))
    monkeypatch.setattr(incremental.os,"geteuid",lambda:0)
    monkeypatch.delenv("XUNJIA_UPGRADE_JOB_ID",raising=False)
    monkeypatch.setattr(sys,"argv",["upgrade.py","--apply","--prefix",str(prefix)])
    with pytest.raises(incremental.IncrementalError,match="SUPERVISED_INSTALLER_REQUIRED"):
        incremental.main()
    assert not called and not list(stage.iterdir())
