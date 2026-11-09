"""Build an incremental target from a retained release and a frozen green source.

No publication or signing happens here. All baseline paths and the retained
reference are explicit; verification evidence must belong to this exact tree.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def release_metadata(prior, *, build_id, source_commit, source_hash, base_builds,
                     reference_build, frontend, gate_hash):
    stale = {'hotfix', 'validation', 'incremental_base_build_id', 'incremental_fix',
             'customer_database_ddl_executed_by_installer', 'source_snapshot_sha256'}
    result = {key: value for key, value in prior.items() if key not in stale}
    result.update(build_id=build_id, source_commit=source_commit, source_is_worktree=True,
        source_snapshot_sha256=source_hash, preserved_release_build_id=reference_build,
        supported_base_build_ids=sorted(set(base_builds)),
        created_utc=datetime.now(timezone.utc).isoformat(),
        frontend_build={key: frontend[key] for key in ('version', 'source_hash')},
        validation={'status': 'frozen_source_gates_passed', 'result_sha256': gate_hash,
                    'artifact_installation': 'requires_separate_acceptance'},
        customer_database_ddl_executed_by_installer={
            'incremental_apply': ['reviewed_qa_history_migration', 'physical_thread_index_if_missing'],
            'fresh_install_apply': 'explicit_recreation_of_xunjia_business_only',
            'check_mode': 'no_ddl'},
        live_chain_e2e='not performed / not claimed')
    return result


def build(reference, baselines, verification, target, output):
    from deploy.common import sha256, verify_bundle
    from deploy.frontend_build import verify_frontend_build
    from deploy.build_incremental import build as build_capsule
    reference, verification, target, output = map(Path, (reference, verification, target, output))
    if target.exists() or target.is_symlink() or output.exists() or output.with_suffix(output.suffix + '.sha256').exists():
        raise ValueError('OUTPUT_ALREADY_EXISTS')
    if target.absolute() != target.resolve() or output.absolute() != output.resolve():
        raise ValueError('OUTPUT_PATH_UNSAFE')
    gate_bytes = verification.read_bytes(); gate = json.loads(gate_bytes)
    required = {'pytest', 'mysql-compat', 'web-unit', 'web-developer', 'web-python-developer',
                'web-build', 'production-web', 'web-browser'}
    if (gate.get('passed') is not True or gate.get('source_drift') != []
            or Path(gate.get('run_root', '')).resolve() != ROOT
            or not required.issubset({row['name'] for row in gate.get('results', [])})
            or any(not row.get('passed') for row in gate.get('results', []))):
        raise ValueError('FROZEN_SOURCE_GATE_REQUIRED')
    for row in gate['results']:
        counts = (row.get('actual_pytest') or {}).get('counts', {})
        if any(counts.get(key, 0) for key in ('failed', 'skipped', 'incomplete')):
            raise ValueError('SOURCE_GATE_HAS_NONPASS_TESTS')
        if row['name'] in ('pytest', 'mysql-compat', 'web-python-developer', 'production-web', 'web-browser'):
            if type(counts.get('passed')) is not int or counts['passed'] <= 0:
                raise ValueError('SOURCE_GATE_EMPTY_TEST_EVIDENCE')
    spec = importlib.util.spec_from_file_location('verified_source_gate', ROOT / 'tests/run_verification.py')
    checker = importlib.util.module_from_spec(spec); spec.loader.exec_module(checker)
    recorded = json.loads((verification.parent / 'source-after.json').read_text())
    if checker.manifest() != recorded:
        raise ValueError('SOURCE_CHANGED_AFTER_VERIFICATION')
    prior = verify_bundle(reference)
    baseline_info = [(Path(path), verify_bundle(Path(path))) for path in baselines]
    provided_bases = {info['build_id'] for _, info in baseline_info}
    if not baseline_info or prior['build_id'] not in provided_bases:
        raise ValueError('PRESERVED_RELEASE_BASELINE_REQUIRED')
    previous_bases = set(prior.get('supported_base_build_ids', []))
    if prior.get('incremental_base_build_id'):
        previous_bases.add(prior['incremental_base_build_id'])
    if not previous_bases.issubset(provided_bases):
        raise ValueError('PRESERVED_SUPPORTED_BASELINES_REQUIRED')
    frontend = verify_frontend_build(ROOT / 'web')
    reference_files = [path for path in reference.rglob('*') if path.is_file()]
    required_bytes = sum(path.stat().st_size for path in reference_files) + 64 * 1024 * 1024
    for destination in (target.parent, output.parent):
        if not destination.is_dir() or shutil.disk_usage(destination).free < required_bytes + 32 * 1024**3:
            raise ValueError('BUILD_SPACE_RESERVE_REQUIRED')
    target.mkdir(mode=0o700)
    # Retain every previous non-frontend artifact, then overlay reviewed source.
    for source in reference_files:
        relative = source.relative_to(reference)
        if relative.as_posix().startswith('frontend/dist/'):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    for module in ('server', 'relay', 'collector', 'deploy', 'scripts', 'sql', 'dify'):
        for source in (ROOT / module).rglob('*'):
            if (not source.is_file() or '__pycache__' in source.parts
                    or source.suffix not in ('.py', '.sh', '.sql', '.yml', '.yaml', '.md', '.html', '.conf', '.example')):
                continue
            if source.is_symlink():raise ValueError('SOURCE_SYMLINK')
            destination = target / ('app' if module in ('server', 'relay', 'collector') else '') / source.relative_to(ROOT)
            destination.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(source, destination)
            if source.suffix == '.py':compile(source.read_bytes(), str(source), 'exec')
    shutil.copytree(ROOT / 'web/dist', target / 'frontend/dist')
    excluded = {'VERSION.json', 'SOURCE-HASHES.json', 'SHA256SUMS.txt', 'config/xunjia.env'}
    snapshot = {path.relative_to(target).as_posix(): sha256(path) for path in sorted(target.rglob('*'))
                if path.is_file() and path.relative_to(target).as_posix() not in excluded}
    build_id = hashlib.sha256(canonical(snapshot)).hexdigest()
    version = release_metadata(prior, build_id=build_id,
        source_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        source_hash=hashlib.sha256(canonical(recorded)).hexdigest(),
        base_builds=[info['build_id'] for _, info in baseline_info], reference_build=prior['build_id'],
        frontend=frontend, gate_hash=hashlib.sha256(gate_bytes).hexdigest())
    (target / 'VERSION.json').write_bytes(canonical(version) + b'\n')
    (target / 'SOURCE-HASHES.json').write_bytes(canonical(snapshot) + b'\n')
    (target / 'SHA256SUMS.txt').write_text(''.join(sha256(path) + '  ' + path.relative_to(target).as_posix() + '\n'
        for path in sorted(target.rglob('*')) if path.is_file()
        and path.relative_to(target).as_posix() not in ('SHA256SUMS.txt', 'config/xunjia.env')))
    verify_bundle(target)
    if checker.manifest() != recorded:raise ValueError('SOURCE_CHANGED_DURING_BUILD')
    result = build_capsule([path for path, _ in baseline_info], target, output)
    result.update(target=str(target), source_gate=str(verification),
                  preserved_release=prior['build_id'], source_snapshot_sha256=version['source_snapshot_sha256'])
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ('reference', 'verification', 'target', 'output'):
        parser.add_argument('--' + argument, type=Path, required=True)
    parser.add_argument('--baseline', type=Path, action='append', required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.reference, args.baseline, args.verification, args.target, args.output), ensure_ascii=False))
