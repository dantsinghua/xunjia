"""Admission and retention gates for reproducible builds, using tiny fixtures."""
from hashlib import sha256
from tests.release.collector_bundle_support import stage_collector_patch
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from scripts import build_verified_update as verified
from tests.release.test_deployment_contract import bundle, manifest


COLLECTOR_MATERIALS = (
    'deploy/collector-qtrade-v22/collector-current.patch',
    'deploy/collector-qtrade-v22/manifest.json',
    'deploy/collector-qtrade-v22/README.md',
    'deploy/collector-qtrade-v22/ORGANIZATION-INTEGRATION.md',
)
RETAINED_RELEASE_INPUTS = ("deploy/manager.py", "deploy/runtime.py", "sql/oceanbase/001_xunjia_schema_mysql.sql")
FROZEN_RELEASE_INPUTS = ("server/app.py", "config/xunjia.env.example", *RETAINED_RELEASE_INPUTS, *COLLECTOR_MATERIALS)


@pytest.fixture
def build_case(tmp_path, monkeypatch):
    root = tmp_path / 'frozen-source'
    stage_collector_patch(root)
    (root / 'tests').mkdir(parents=True)
    (root / 'tests/run_verification.py').write_text(
        "from hashlib import sha256\n"
        "from pathlib import Path\n\n"
        "def manifest():\n"
        "    root = Path(__file__).resolve().parents[1]\n"
        f"    names = {FROZEN_RELEASE_INPUTS!r}\n"
        "    return {name: sha256((root / name).read_bytes()).hexdigest() for name in names}\n"
    )
    (root / 'server').mkdir()
    from pathlib import Path
    template = root / "config/xunjia.env.example"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_bytes((Path(__file__).resolve().parents[2] / "config/xunjia.env.example").read_bytes())
    (root / 'server/app.py').write_text('# frozen synthetic source\n')
    (root / 'web/dist').mkdir(parents=True)
    (root / 'web/dist/index.html').write_text('<main>synthetic frozen UI</main>')
    monkeypatch.setattr(verified, 'ROOT', root)
    baseline = bundle(tmp_path, 'legacy-reviewed')
    reference = bundle(tmp_path, 'eeb-reference')
    metadata = json.loads((reference / 'VERSION.json').read_text())
    metadata.update(supported_base_build_ids=['legacy-reviewed'],
        preserved_features=['DPR', 'private-intents', 'QA-history', 'recovery-login'],
        python='3.12', architectures=['aarch64'])
    (reference / 'VERSION.json').write_text(json.dumps(metadata))
    (reference / 'runtime').mkdir()
    (reference / 'runtime/retained-resource').write_bytes(b'retained-original-runtime')
    manifest(reference)
    for name in RETAINED_RELEASE_INPUTS:
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((reference / name).read_bytes())
    evidence = tmp_path / 'evidence'
    evidence.mkdir()
    names = ['pytest', 'mysql-compat', 'web-unit', 'web-developer', 'web-python-developer',
             'web-build', 'production-web', 'web-browser']
    gate = dict(passed=True, source_drift=[], run_root=str(root), results=[
        dict(name=name, passed=True, actual_pytest={'counts': {'passed': 1, 'failed': 0, 'skipped': 0,
                                                              'incomplete': 0}})
        for name in names])
    verification = evidence / 'result.json'
    verification.write_text(json.dumps(gate))
    frozen = {name: sha256((root / name).read_bytes()).hexdigest() for name in FROZEN_RELEASE_INPUTS}
    (evidence / 'source-after.json').write_text(json.dumps(frozen))
    import deploy.frontend_build
    import deploy.build_incremental
    monkeypatch.setattr(deploy.frontend_build, 'verify_frontend_build',
                        lambda _, dist=None: dict(version='synthetic-ui', source_hash='synthetic-ui-hash'))
    monkeypatch.setattr(verified.shutil, 'disk_usage', lambda _: SimpleNamespace(free=128 * 1024**3))
    monkeypatch.setattr(verified.subprocess, 'check_output', lambda *args, **kwargs: 'synthetic-commit\n')
    capsules = []
    def capsule(baselines, target, output):
        capsules.append((list(baselines), target))
        output.write_text('# synthetic capsule only\n')
        # Materialize both staged outputs, as the real capsule builder does.
        output.write_bytes(b'# synthetic offline capsule\n')
        output.with_name(output.name + '.sha256').write_text(
            __import__('hashlib').sha256(output.read_bytes()).hexdigest() + '  ' + output.name + '\n')
        return {'build_id': json.loads((target / 'VERSION.json').read_text())['build_id']}
    monkeypatch.setattr(deploy.build_incremental, 'build', capsule)
    return SimpleNamespace(root=root, baseline=baseline, reference=reference, gate=gate,
        verification=verification, target=tmp_path / 'target', output=tmp_path / 'upgrade.py', capsules=capsules)


def run(case, baselines=None):
    return verified.build(case.reference, baselines if baselines is not None else [case.baseline, case.reference],
                          case.verification, case.target, case.output)


@pytest.mark.parametrize('fault', ['red', 'drift', 'wrong-tree', 'missing-mysql', 'skipped', 'missing-reference'])
def test_unverified_or_incomplete_inputs_fail_before_creating_build_outputs(build_case, fault):
    case = build_case
    gate = deepcopy(case.gate)
    baselines = None
    if fault == 'red':
        gate['passed'] = False
    elif fault == 'drift':
        gate['source_drift'] = ['server/app.py']
    elif fault == 'wrong-tree':
        gate['run_root'] = str(case.root / 'other-tree')
    elif fault == 'missing-mysql':
        gate['results'] = [row for row in gate['results'] if row['name'] != 'mysql-compat']
    elif fault == 'skipped':
        gate['results'][0]['actual_pytest']['counts']['skipped'] = 1
    else:
        baselines = [case.baseline]
    case.verification.write_text(json.dumps(gate))
    with pytest.raises(ValueError):
        run(case, baselines)
    assert not case.target.exists() and not case.output.exists() and case.capsules == []


def test_source_changed_since_gate_cannot_be_built(build_case):
    case = build_case
    (case.verification.parent / 'source-after.json').write_text(json.dumps({'server/app.py': 'older-source-hash'}))
    with pytest.raises(ValueError, match='SOURCE_CHANGED_AFTER_VERIFICATION'):
        run(case)
    assert not case.target.exists() and case.capsules == []


def test_retained_reference_baselines_cannot_silently_disappear(build_case):
    case = build_case
    with pytest.raises(ValueError, match='PRESERVED_RELEASE_BASELINE_REQUIRED'):
        run(case, [])
    assert not case.target.exists() and case.capsules == []
    # The requested reference must be present; an older transitive baseline is optional.
    release = run(case, [case.reference])
    from pathlib import Path
    import json
    version = json.loads((Path(release['target']) / 'VERSION.json').read_bytes())
    reference = json.loads((case.reference / 'VERSION.json').read_bytes())
    assert version['supported_base_build_ids'] == [reference['build_id']]


def test_empty_pytest_evidence_cannot_be_relabelled_frozen_green(build_case):
    case = build_case
    gate = deepcopy(case.gate)
    gate['results'][0]['actual_pytest']['counts']['passed'] = 0
    case.verification.write_text(json.dumps(gate))
    with pytest.raises(ValueError, match='(?i)(gate|test|evidence)'):
        run(case)
    assert not case.target.exists() and case.capsules == []


def test_retained_assets_features_and_full_baseline_list_survive_source_overlay(build_case):
    case = build_case
    before = (case.reference / 'runtime/retained-resource').read_bytes()
    run(case)
    version = json.loads((case.target / 'VERSION.json').read_text())
    assert version['supported_base_build_ids'] == ['eeb-reference', 'legacy-reviewed']
    assert version['preserved_features'] == ['DPR', 'private-intents', 'QA-history', 'recovery-login']
    assert version['preserved_release_build_id'] == 'eeb-reference'
    assert (case.target / 'runtime/retained-resource').read_bytes() == before
    assert (case.target / 'app/server/app.py').read_bytes() == (case.root / 'server/app.py').read_bytes()
    assert version['validation']['artifact_installation'] == 'requires_separate_acceptance'
    assert version['customer_database_ddl_executed_by_installer']['check_mode'] == 'no_ddl'
    for name in (*RETAINED_RELEASE_INPUTS, *COLLECTOR_MATERIALS):
        assert (case.target / name).read_bytes() == (case.root / name).read_bytes()


def test_verified_update_rejects_collector_patch_changed_after_freeze(build_case):
    case = build_case
    patch = case.root / "deploy/collector-qtrade-v22/collector-current.patch"
    patch.write_bytes(patch.read_bytes() + b"changed after freeze")
    with pytest.raises(ValueError, match="SOURCE_CHANGED_AFTER_VERIFICATION"):
        run(case, [case.baseline, case.reference])
    assert not case.target.exists()
    assert not case.output.exists()
