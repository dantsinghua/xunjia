"""Build an incremental target from a retained release and a frozen green source.

No publication happens here; the target is signed only with an explicit
--signing-key. All baseline paths and the retained reference are explicit;
verification evidence must belong to this exact tree.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def release_metadata(prior, *, build_id, source_commit, source_hash, base_builds,
                     reference_build, frontend, gate_hash, collector_runtime=None, rollback_compatible_builds=()):
    stale = {'hotfix', 'validation', 'incremental_base_build_id', 'incremental_fix',
             'customer_database_ddl_executed_by_installer', 'source_snapshot_sha256'}
    if not set(rollback_compatible_builds) <= set(base_builds):
        raise ValueError('ROLLBACK_BASE_NOT_IN_VERIFIED_INPUTS')
    result = {key: value for key, value in prior.items() if key not in stale}
    result['rollback_compatible_builds'] = sorted(set(rollback_compatible_builds))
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
    if collector_runtime is not None:
        result['collector_runtime'] = collector_runtime
    return result


def collector_inputs(root, reference, prior, wheel=None):
    from deploy.build_offline import collector_files
    if wheel is None:
        retained = prior.get('collector_runtime')
        if not retained:
            artifacts = reference / 'collector-runtime'
            if (artifacts / 'collector-runtime-manifest.json').exists() or any(artifacts.glob('xunjia_collector_runtime-*.whl')):
                raise ValueError('COLLECTOR_RUNTIME_WHEEL_REQUIRED')
            return {}  # 原版只交付应用的布局可继续仅更新应用。
        retained = Path(retained)
        if retained.parent != Path('collector-runtime') or retained.suffix != '.whl':
            raise ValueError('COLLECTOR_RUNTIME_WHEEL_REQUIRED')
        wheel = reference / retained
    return collector_files(root, Path(wheel))


def copy_artifact(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def copy_reference(reference, reference_files, target, collector, previous_wheel=None, *, inputs=None):
    from deploy.common import sha256
    from deploy.build_offline import input_files
    if inputs is None:inputs=input_files(ROOT)
    managed_roots={'app','deploy','scripts','sql','dify','tests'}
    for name, expected in reference_files.items():
        relative = Path(name)
        # A platform baseline may supply binary dependencies, never retired application sources.
        if relative.parts[0] in managed_roots and name not in inputs and name!='app/requirements.lock':
            continue
        # Only immutable manifest entries are inherited. All config, even
        # accidentally manifested site files, comes from reviewed templates.
        if relative.parts[0] == 'config' or relative.parts[:2] == ('frontend', 'dist'):
            continue
        if relative.parent == Path('collector-runtime') and (
                name == previous_wheel or relative.match('xunjia_collector_runtime-*.whl')
                or relative.name == 'collector-runtime-manifest.json'):
            continue
        source = reference / relative
        if source.resolve() != source.absolute() or not source.is_file():
            raise ValueError('REFERENCE_INPUT_CHANGED')
        copy_artifact(source, target / relative)
        if sha256(target / relative) != expected:
            raise ValueError('REFERENCE_INPUT_CHANGED')
    for name, source in collector.items():
        copy_artifact(source, target / name)


def copy_release_configuration(inputs, target):
    from deploy.build_offline import template_is_clean, validate_auth_template
    from deploy.incremental import verify_release_files
    files = {name: source for name, source in inputs.items() if name.startswith('config/') and source.is_file()}
    template = 'config/xunjia.env.example'
    verify_release_files(files)
    if template not in files:raise ValueError('CONFIG_TEMPLATE_MISSING')
    for name, source in files.items():
        if source.resolve() != source.absolute() or not source.is_file():
            raise ValueError('SOURCE_CONFIG_UNSAFE')
        copy_artifact(source, target / name)
    template_is_clean(target / template)
    if 'config/institution-auth.example.yaml' in files:
        validate_auth_template(target / 'config/institution-auth.example.yaml')
    initial = target / 'config/xunjia.env'
    shutil.copyfile(target / 'config/xunjia.env.example', initial)
    initial.chmod(0o600)


def publish_staged(stage, script, target, output):
    # The script becomes visible last. Exclusive destination creation keeps a
    # concurrent build from overwriting another candidate or its checksum.
    checksum = output.with_name(output.name + '.sha256')
    staged_sum = script.with_name(script.name + '.sha256')
    target.mkdir(mode=0o700)
    try:
        os.replace(stage, target)
        os.link(staged_sum, checksum)
        try:
            os.link(script, output)
        except BaseException:
            checksum.unlink()
            raise
    except BaseException:
        if stage.exists():
            target.rmdir()
        else:
            os.rename(target, stage)
        raise



def build(reference, baselines, verification, target, output, *, collector_wheel=None, signing_key=None, release_sequence=None,
          authorize_control_bootstrap=False, rollback_compatible_builds=()):
    from deploy.common import sha256, verify_bundle
    from deploy.frontend_build import verify_frontend_build
    from deploy.incremental import manifest
    reference, verification, target, output = map(Path, (reference, verification, target, output))
    baselines = list(map(Path, baselines))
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
    roots = {reference, *baselines}
    manifest_hashes = {path: sha256(path / 'SHA256SUMS.txt') for path in roots}
    prior = verify_bundle(reference)
    baseline_info = [(Path(path), verify_bundle(Path(path))) for path in baselines]
    provided_bases = {info['build_id'] for _, info in baseline_info}
    if not baseline_info or prior['build_id'] not in provided_bases:
        raise ValueError('PRESERVED_RELEASE_BASELINE_REQUIRED')
    frontend = verify_frontend_build(ROOT / 'web')
    collector = collector_inputs(ROOT, reference, prior, collector_wheel)
    reference_files = manifest(reference)
    required_bytes = sum((reference / name).stat().st_size for name in reference_files if not name.startswith('config/')) + 64 * 1024 * 1024
    for destination in (target.parent, output.parent):
        if not destination.is_dir() or shutil.disk_usage(destination).free < required_bytes + 32 * 1024**3:
            raise ValueError('BUILD_SPACE_RESERVE_REQUIRED')
    with tempfile.TemporaryDirectory(dir=target.parent) as work, tempfile.TemporaryDirectory(dir=output.parent) as release:
        stage = Path(work) / 'target'
        stage.mkdir(mode=0o700)
        script = Path(release) / output.name
        result = assemble(reference, reference_files, stage, script, collector, prior, frontend,
                          recorded, provided_bases, gate_bytes, baseline_info, signing_key=signing_key,
                          release_sequence=release_sequence, authorize_control_bootstrap=authorize_control_bootstrap,
                          rollback_compatible_builds=rollback_compatible_builds)
        if checker.manifest() != recorded:
            raise ValueError('SOURCE_CHANGED_DURING_BUILD')
        if any(sha256(path / 'SHA256SUMS.txt') != expected for path, expected in manifest_hashes.items()):
            raise ValueError('REFERENCE_INPUT_CHANGED')
        publish_staged(stage, script, target, output)
    result.update(script=str(output), target=str(target), source_gate=str(verification),
                  preserved_release=prior['build_id'], source_snapshot_sha256=hashlib.sha256(canonical(recorded)).hexdigest())
    return result


def assemble(reference, reference_files, target, output, collector, prior, frontend,
             recorded, provided_bases, gate_bytes, baseline_info, *, signing_key=None, release_sequence=None,
             authorize_control_bootstrap=False, rollback_compatible_builds=()):
    from deploy.build_incremental import build as build_capsule
    from deploy.build_offline import collector_files, input_files
    from deploy.common import sha256, verify_bundle
    from deploy.frontend_build import verify_frontend_build
    wheel_name = next((name for name in collector if name.endswith('.whl')), None)
    inputs = input_files(ROOT,release=True)
    copy_reference(reference, reference_files, target, collector, prior.get('collector_runtime'), inputs=inputs)
    copy_release_configuration(inputs, target)
    for name, source in inputs.items():
        if name.partition('/')[0] not in ('app','deploy','scripts','sql','dify'):
            continue
        expected = recorded.get(source.relative_to(ROOT).as_posix())
        if expected is None:continue  # Unfrozen material cannot replace an immutable baseline entry.
        if source.absolute() != source.resolve():raise ValueError('SOURCE_SYMLINK')
        destination = target / name
        copy_artifact(source, destination)
        if sha256(destination) != expected:raise ValueError('SOURCE_CHANGED_DURING_BUILD')
        if source.suffix == '.py':compile(destination.read_bytes(), str(source), 'exec')
    if wheel_name is not None:
        collector_files(target / 'app', target / wheel_name)
    shutil.copytree(ROOT / 'web/dist', target / 'frontend/dist')
    if verify_frontend_build(ROOT / 'web', target / 'frontend/dist') != frontend:
        raise ValueError('FRONTEND_CHANGED_DURING_BUILD')
    excluded = {'VERSION.json', 'SOURCE-HASHES.json', 'SHA256SUMS.txt', 'config/xunjia.env'}
    snapshot = {path.relative_to(target).as_posix(): sha256(path) for path in sorted(target.rglob('*'))
                if path.is_file() and path.relative_to(target).as_posix() not in excluded}
    build_id = hashlib.sha256(canonical(snapshot)).hexdigest()
    version = release_metadata(prior, build_id=build_id,
        source_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        source_hash=hashlib.sha256(canonical(recorded)).hexdigest(),
        base_builds=[info['build_id'] for _, info in baseline_info], reference_build=prior['build_id'],
        frontend=frontend, gate_hash=hashlib.sha256(gate_bytes).hexdigest(), collector_runtime=wheel_name,
        rollback_compatible_builds=rollback_compatible_builds)
    (target / 'VERSION.json').write_bytes(canonical(version) + b'\n')
    (target / 'SOURCE-HASHES.json').write_bytes(canonical(snapshot) + b'\n')
    (target / 'SHA256SUMS.txt').write_text(''.join(sha256(path) + '  ' + path.relative_to(target).as_posix() + '\n'
        for path in sorted(target.rglob('*')) if path.is_file()
        and path.relative_to(target).as_posix() not in ('SHA256SUMS.txt', 'config/xunjia.env')))
    verify_bundle(target)
    if signing_key is not None:
        from deploy.release_signature import sign_bundle
        from relay.upgrade_package import signing_passphrase
        pem = Path(signing_key).read_bytes()
        sign_bundle(target, pem, password=signing_passphrase(pem))
    options = {key: value for key, value in (('release_sequence', release_sequence),
               ('authorize_control_bootstrap', authorize_control_bootstrap)) if value}
    return build_capsule([path for path, _ in baseline_info], target, output, **options)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ('reference', 'verification', 'target', 'output'):
        parser.add_argument('--' + argument, type=Path, required=True)
    parser.add_argument('--baseline', type=Path, action='append', required=True)
    parser.add_argument('--collector-wheel', type=Path, help='Matching collector wheel; otherwise verify the wheel from the reference release')
    parser.add_argument('--signing-key', type=Path, help='Ed25519 PEM signing the target SHA256SUMS.txt')
    parser.add_argument('--release-sequence', type=int, help='Strictly increasing release number for downgrade protection')
    parser.add_argument('--rollback-compatible-build', action='append', default=[],
                        help='Verified prior build that can operate on the post-migration database (repeatable)')
    parser.add_argument('--authorize-control-bootstrap', action='store_true',
                        help='Reviewed change of the frozen control bootstrap, signed into the capsule')
    args = parser.parse_args()
    print(json.dumps(build(args.reference, args.baseline, args.verification, args.target, args.output,
                           collector_wheel=args.collector_wheel, signing_key=args.signing_key,
                           release_sequence=args.release_sequence,
                           authorize_control_bootstrap=args.authorize_control_bootstrap,
                           rollback_compatible_builds=args.rollback_compatible_build), ensure_ascii=False))
