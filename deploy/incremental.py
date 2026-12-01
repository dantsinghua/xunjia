"""Offline incremental capsule. Reuses verified assets and bounded migration plans.

The builder fills CAPSULE/PAYLOAD. Default mode prepares and checks, --apply
switches the dedicated Xunjia release and mounts /xunjia/ transactionally.
"""
from __future__ import annotations
import argparse
import base64
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zlib

CAPSULE = None
PAYLOAD = {}

class IncrementalError(ValueError):
    pass


# Kept inside the executable capsule: existing installations need no new import.
RELEASE_CONFIG = frozenset({
    'config/xunjia.env.example', 'config/README.md', 'config/institution-connection.example.json',
    'config/institution-auth.example.yaml', 'config/bond-dictionary.mysql.example.json',
    'config/bond-dictionary.file.example.json', 'config/qt-connection.example.json',
    'config/qt-journal.example.json', 'config/aggregation-measurement.json',
    'config/aggregation-profile.measured.json',
})

def verify_release_files(names):
    for name in names:
        relative(name)
        if name.startswith('config/') and name not in RELEASE_CONFIG:
            raise IncrementalError('SITE_CONFIG_IN_RELEASE')

def config_changes(before, after):
    """Public difference metadata only: never values, digests or link targets."""
    entries=[];changed=[name for name in sorted(set(before)|set(after)) if before.get(name)!=after.get(name)]
    for name in changed:
        path=Path(name)
        if (not name or len(name)>240 or path.is_absolute() or path.as_posix()!=name
                or '..' in path.parts or '\\' in name or ':' in name
                or any(ord(char)<32 or ord(char)==127 for char in name)):
            continue
        if len(entries)>=50:break
        kind='added' if name not in before else 'removed' if name not in after else 'changed'
        fields=[] if kind!='changed' else [label for key,label in
            (('sha256','content'),('mode','permissions'),('link','link'))
            if before[name].get(key)!=after[name].get(key)]
        entries.append({'path':name,'change':kind,'fields':fields})
    return {'entries':entries,'total':len(changed),'omitted':len(changed)-len(entries)}


def configuration_changed(code, before, after):
    # Capture the first mismatch before an internal rollback can add more changes.
    try:
        print(json.dumps({'code':code,'phase':'checking','config_changes':config_changes(before,after)},
                         ensure_ascii=True),file=sys.stderr,flush=True)
    except (OSError,UnicodeError):
        pass
    raise IncrementalError(code)


def check_institution_transaction(values):
    raw=values.get('XUNJIA_INSTITUTION_CONFIG','').strip()
    if raw:
        path=Path(raw).expanduser()
    elif values.get('XUNJIA_STATE_DIR','').strip():
        path=Path(values['XUNJIA_STATE_DIR'])/'institution-connection.json'
    else:
        return
    if os.path.lexists(path.with_name('.'+path.name+'.transition.json')):
        raise IncrementalError('INSTITUTION_CONFIG_RECOVERY_REQUIRED')


def require_execution_environment(meta):
    if sys.version_info[:2] != (3, 12):
        raise IncrementalError('UPGRADE_EXECUTION_PYTHON312_REQUIRED')
    if any(meta.get(key) for key in ('automatic_reply_migration', 'automatic_qa_history_migration',
                                    'automatic_physical_index_migration', 'automatic_review_schema_migration',
                                    'automatic_quote_index_migration')):
        try:
            importlib.import_module('pymysql')
        except ImportError:
            raise IncrementalError('UPGRADE_PYMYSQL_REQUIRED') from None


def require_trusted_tree(root):
    """Only import deployment code from an owner-controlled verified tree."""
    root = Path(root).absolute()
    if root.resolve() != root or not root.is_dir():
        raise IncrementalError('UPGRADE_INPUT_PATH_UNTRUSTED')
    owners = {0, os.geteuid()}
    for parent in root.parents:
        info = parent.stat()
        if info.st_uid not in owners:
            raise IncrementalError('UPGRADE_INPUT_PARENT_OWNER_UNTRUSTED')
        # A sticky shared temporary ancestor cannot rename another owner's child.
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise IncrementalError('UPGRADE_INPUT_PARENT_WRITABLE')
    for path in (root, *root.rglob('*')):
        info = path.lstat()
        if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or info.st_uid not in owners or info.st_mode & 0o022):
            raise IncrementalError('UPGRADE_INPUT_OWNER_OR_PERMISSIONS_UNTRUSTED')

_DIGESTS = {}


def digest(path):
    # Repeated tree checks in one run reuse hashes of unchanged (inode, mtime, size) files.
    info = Path(path).stat()
    key = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    if key in _DIGESTS:
        return _DIGESTS[key]
    value = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    after = Path(path).stat()
    if (after.st_ino, after.st_mtime_ns, after.st_size) == (info.st_ino, info.st_mtime_ns, info.st_size):
        _DIGESTS[key] = value.hexdigest()
    return value.hexdigest()

def relative(name):
    if not isinstance(name, str) or not name or '\\' in name or any(ord(c) < 32 for c in name):
        raise IncrementalError('UNSAFE_PACKAGE_PATH')
    path = Path(name)
    if path.is_absolute() or '..' in path.parts or path.as_posix() != name:
        raise IncrementalError('UNSAFE_PACKAGE_PATH')
    return path

def manifest(root):
    result = {}
    for line in (Path(root) / 'SHA256SUMS.txt').read_text(encoding='utf8').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match:
            raise IncrementalError('INVALID_MANIFEST')
        name = relative(match[2]).as_posix()
        if name in result or name in ('SHA256SUMS.txt', 'config/xunjia.env'):
            raise IncrementalError('INVALID_MANIFEST')
        result[name] = match[1]
    if 'VERSION.json' not in result:
        raise IncrementalError('INVALID_MANIFEST')
    return result

def verify_tree(root, expected_build, expected_manifest):
    root = Path(root).absolute()
    if root.resolve() != root or not root.is_dir():
        raise IncrementalError('PACKAGE_PATH_INVALID')
    for item in root.rglob('*'):
        if item.is_symlink() or not (item.is_file() or item.is_dir()):
            raise IncrementalError('PACKAGE_LINK_OR_SPECIAL_FILE')
    if digest(root / 'SHA256SUMS.txt') != expected_manifest:
        raise IncrementalError('PACKAGE_MANIFEST_MISMATCH')
    names = manifest(root)
    for name, wanted in names.items():
        path = root / name
        if not path.is_file() or digest(path) != wanted:
            raise IncrementalError('PACKAGE_INPUT_CHANGED')
    version = json.loads((root / 'VERSION.json').read_text(encoding='utf8'))
    if version.get('build_id') != expected_build:
        raise IncrementalError('PACKAGE_BUILD_MISMATCH')
    for item in root.rglob('*'):
        if item.is_file():
            name = item.relative_to(root).as_posix()
            if name not in names and name != 'SHA256SUMS.txt' and not name.startswith('config/'):
                raise IncrementalError('UNLISTED_PACKAGE_INPUT')
    return names

def checked_capsule():
    if not isinstance(CAPSULE, dict) or CAPSULE.get('schema') != 1:
        raise IncrementalError('BUILT_CAPSULE_REQUIRED')
    verify_release_files(CAPSULE['files'])
    for name, sha in CAPSULE['files'].items():
        relative(name)
        if name == 'config/xunjia.env' or not re.fullmatch('[0-9a-f]{64}', sha):
            raise IncrementalError('INVALID_CAPSULE')
        if type(CAPSULE['sizes'].get(name)) is not int or CAPSULE['sizes'][name] < 0:
            raise IncrementalError('INVALID_CAPSULE')
    if set(PAYLOAD) - CAPSULE['files'].keys():
        raise IncrementalError('INVALID_CAPSULE')
    if CAPSULE['files'].get('SHA256SUMS.txt') != CAPSULE['manifest_sha256']:
        raise IncrementalError('INVALID_CAPSULE')
    return CAPSULE

def supported_base(root):
    meta = checked_capsule()
    root = Path(root).absolute()
    sha = digest(root / 'SHA256SUMS.txt')
    build = meta['baselines'].get(sha)
    if not build:
        raise IncrementalError('BASE_RELEASE_NOT_SUPPORTED')
    verify_tree(root, build, sha)
    return root

def decode_payload(name):
    expected = CAPSULE['sizes'][name]
    inflater = zlib.decompressobj()
    raw = inflater.decompress(base64.b64decode(PAYLOAD[name], validate=True), expected + 1)
    if (len(raw) != expected or not inflater.eof or inflater.unconsumed_tail or inflater.unused_data
            or hashlib.sha256(raw).hexdigest() != CAPSULE['files'][name]):
        raise IncrementalError('PAYLOAD_INTEGRITY_FAILED')
    return raw

def write_bundle_signature(root):
    """Restore the target bundle's detached signature carried inside this capsule."""
    record = CAPSULE.get('bundle_signature')
    path = Path(root) / 'config/RELEASE-SIGNATURE.json'
    if record is None or path.exists():
        return
    if (not isinstance(record, dict) or record.get('sha256sums_sha256') != CAPSULE['manifest_sha256']):
        raise IncrementalError('BUNDLE_SIGNATURE_INVALID')
    path.write_text(json.dumps(record, sort_keys=True) + '\n', encoding='ascii')
    path.chmod(0o644)


def materialize(base, destination=None):
    meta = checked_capsule()
    source = supported_base(base)
    target = Path(destination).absolute() if destination is not None else source.parent / ('xunjia-update-' + meta['build_id'][:16])
    if (target.parent.resolve() != target.parent or target == source or target.is_symlink()
            or target.is_relative_to(source) or source.is_relative_to(target)):
        raise IncrementalError('UNSAFE_TARGET_PATH')
    if target.exists():
        verify_tree(target, meta['build_id'], meta['manifest_sha256'])
        write_bundle_signature(target)
        return target
    required = sum(meta['sizes'].values()) + 64 * 1024 * 1024
    if shutil.disk_usage(target.parent).free < required:
        raise IncrementalError('INSUFFICIENT_DISK_SPACE')
    with tempfile.TemporaryDirectory(prefix='.xunjia-incremental-', dir=target.parent) as temporary:
        stage = Path(temporary) / 'bundle'
        stage.mkdir(mode=0o700)
        for name, wanted in meta['files'].items():
            dest = stage / relative(name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if name in PAYLOAD:
                dest.write_bytes(decode_payload(name))
            else:
                origin = source / name
                if origin.is_symlink() or not origin.is_file() or digest(origin) != wanted:
                    raise IncrementalError('REUSED_ASSET_MISMATCH')
                shutil.copyfile(origin, dest)
            if digest(dest) != wanted:
                raise IncrementalError('STAGED_HASH_MISMATCH')
            dest.chmod(0o755 if name.endswith('.sh') or name == 'runtime/tools/busybox-aarch64' else 0o644)
        # Customer credentials are neither copied from the base nor regenerated.
        envfile = stage / 'config/xunjia.env'
        shutil.copyfile(stage / 'config/xunjia.env.example', envfile)
        envfile.chmod(0o600)
        write_bundle_signature(stage)
        verify_tree(stage, meta['build_id'], meta['manifest_sha256'])
        supported_base(source)
        os.rename(stage, target)
    return target

DISCOVERY_ROOTS = (Path('/home'), Path('/root'))


def bundle_candidates(prefix=Path('/home/xunjia')):
    """Bounded, read-only discovery; remembered locations are hints, never proof."""
    prefix = Path(prefix).absolute()
    found = {}
    def add(value):
        if not isinstance(value, (str, Path)) or not str(value):
            return
        try:
            path = Path(value).expanduser().absolute()
            if path.resolve() == path and path.is_dir():
                found.setdefault(str(path), path)
        except (OSError, ValueError, RuntimeError):
            pass
    add(os.environ.get('XUNJIA_UPGRADE_BASE_HINT', ''))
    try:
        config = prefix / 'config/upgrade-channel.json'
        if not config.is_symlink() and config.is_file() and config.stat().st_size <= 32768:
            value = json.loads(config.read_text())
            if isinstance(value, dict):add(value.get('base_bundle'))
    except (OSError, ValueError, TypeError):
        pass
    try:
        import sqlite3
        journal = prefix / 'state/upgrade/upgrades.db'
        if journal.resolve() == journal and journal.is_file():
            with contextlib.closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                row = db.execute("SELECT value FROM setting WHERE key='base_bundle'").fetchone()
                if row and len(row[0]) <= 8192:add(json.loads(row[0]))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        pass
    add(Path.cwd())
    add(Path(__file__).absolute().parent)
    cache = prefix / 'state/upgrade/bundles'
    add(cache)
    try:
        if cache.resolve() == cache and cache.is_dir():
            for child in sorted(cache.iterdir())[:512]:add(child)
    except OSError:
        pass
    visited = 0
    def product_directory(name):
        name = name.lower()
        return name.startswith(('xunjia', 'xj-', 'xjbridge')) or name in ('loginfix', 'update-ready', 'unpack', 'verified', 'remote')
    def scan(parent, depth):
        nonlocal visited
        if depth < 0 or visited >= 2048:
            return
        try:
            if parent.resolve() != parent or not parent.is_dir():return
            children = sorted(parent.iterdir())[:512]
        except (OSError, RuntimeError):
            return
        for child in children:
            visited += 1
            if visited > 2048:return
            if not product_directory(child.name):continue
            add(child)
            # A bundle's contents are verified later, not recursively searched.
            if not (child / 'SHA256SUMS.txt').is_file():scan(child, depth - 1)
    for parent in DISCOVERY_ROOTS:scan(Path(parent).absolute(), 3)
    return list(found.values())


def installed_build(prefix):
    try:
        current = json.loads((Path(prefix) / 'app/VERSION.json').read_text()).get('build_id')
    except (OSError, ValueError, AttributeError):
        raise IncrementalError('INSTALLED_BUILD_UNPROVEN') from None
    if not isinstance(current, str) or not current:
        raise IncrementalError('INSTALLED_BUILD_UNPROVEN')
    if current not in set(CAPSULE['baselines'].values()) | {CAPSULE['build_id']}:
        raise IncrementalError('INSTALLED_BUILD_NOT_SUPPORTED')
    return current


def discover_base(prefix=Path('/home/xunjia')):
    current = installed_build(prefix)
    matches = []
    for root in bundle_candidates(prefix):
        try:
            sha = digest(root / 'SHA256SUMS.txt')
            build = CAPSULE['baselines'].get(sha)
            if build is not None:matches.append((build != current, str(root), root))
        except OSError:
            continue
    # Every supported base has an authenticated manifest and the capsule carries
    # all differences needed to reconstruct exactly the same target. Prefer the
    # running version, then use another verified supported base when necessary.
    for _, _, root in sorted(matches):
        try:
            return supported_base(root)
        except (IncrementalError, OSError, ValueError):
            continue
    raise IncrementalError('NO_INTACT_SUPPORTED_BASE_BUNDLE')


def prepare_automatic(prefix):
    """Keep the next exact baseline in a stable managed cache, not next to a ZIP."""
    prefix = Path(prefix).absolute()
    if prefix.resolve() != prefix or len(prefix.parts) < 3:
        raise IncrementalError('UNSAFE_PREFIX')
    current = installed_build(prefix)
    if current == CAPSULE['build_id']:
        for candidate in bundle_candidates(prefix):
            try:
                verify_tree(candidate, CAPSULE['build_id'], CAPSULE['manifest_sha256'])
                return candidate
            except (IncrementalError, OSError, ValueError):
                continue
    base = discover_base(prefix)
    cache = prefix / 'state/upgrade/bundles'
    if cache.resolve() != cache:
        raise IncrementalError('UNSAFE_TARGET_PATH')
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    return materialize(base, cache / ('xunjia-update-' + CAPSULE['build_id'][:16]))

def verify_installed_files(prefix, build):
    import common
    expected = CAPSULE.get('installed_files', {}).get(build)
    if not expected or common.snapshot_payload(Path(prefix) / 'app') != expected:
        raise IncrementalError('INSTALLED_FILES_DO_NOT_MATCH_REVIEWED_BASELINE')

MIGRATION_FLAGS = (('database', 'automatic_reply_migration'), ('qa_history', 'automatic_qa_history_migration'),
                   ('physical_index', 'automatic_physical_index_migration'),
                   ('review_schema', 'automatic_review_schema_migration'),
                   ('quote_index', 'automatic_quote_index_migration'))


def existing_build(prefix, meta):
    cfg = prefix / 'config'
    if not (cfg / 'xunjia.env').is_file() or not (prefix / 'app/server/app.py').is_file():
        raise IncrementalError('EXISTING_INSTALL_REQUIRED_NO_FRESH_INSTALL')
    installed = prefix / 'app/VERSION.json'
    if not installed.is_file():
        raise IncrementalError('INSTALLED_BUILD_UNPROVEN')
    current_build = json.loads(installed.read_text())['build_id']
    if current_build not in set(meta['baselines'].values()) | {meta['build_id']}:
        raise IncrementalError('INSTALLED_BUILD_NOT_SUPPORTED')
    return current_build


def preflight_install(ctl, meta, bundle, prefix, current_build, migrating, nginx_config, common, mount_xunjia):
    plan = ctl.preflight()
    runtime_values = common.effective_env(common.read_env(prefix/'config'/'xunjia.env'), prefix, prefix/'app')
    check_institution_transaction(runtime_values)
    if migrating:
        current = ctl.current()
        if current is None or ctl.validate_release(current).get('build_id') != current_build:
            raise IncrementalError('INSTALLED_RELEASE_METADATA_MISMATCH')
        ctl.verify_installed(liveness=True)
    config_root = Path('/etc/nginx') if nginx_config is None else Path(nginx_config)
    mount_xunjia.plan(config_root, Path(bundle) / 'deploy', backend=mount_xunjia.backend_url(runtime_values),backup_root=prefix/'state/nginx-mount')
    if meta.get('independent_upgrade_control'):
        from control_contract import check_installed
        try:
            control_plan = check_installed(bundle, prefix, installing=True,
                                           authorization=meta.get('control_authorization'))
        except ValueError as exc:
            raise IncrementalError(str(exc)) from None
    else:
        control_plan = None
    return plan, config_root, control_plan


def default_migration(name):
    if name == 'database':
        from incremental_database import run as migrate
    elif name == 'qa_history':
        from qa_history_migration import run as migrate
    elif name == 'physical_index':
        from physical_thread_migration import run as migrate
    elif name == 'review_schema':
        from physical_thread_migration import run_review as migrate
    else:
        from physical_thread_migration import run_quote_indexes as migrate
    return migrate


def check_migrations(prefix, report, enabled, functions):
    resolved = {}
    for name in enabled:
        default = default_migration(name)
        resolved[name] = functions[name] or default
        report[name] = resolved[name](prefix, apply=False)
    return resolved


def migrate_reply_column(ctl, prefix, current_build, before, database_function, report, common):
    with ctl.lock():
        ctl.ensure_idle()
        verify_installed_files(prefix, current_build)
        if common.config_fingerprint(prefix / 'config') != before:
            raise IncrementalError('CONFIG_CHANGED_DURING_CHECK')
        ctl.service.validate()
        if not ctl.service.active():
            raise IncrementalError('SERVICE_CHANGED_BEFORE_MIGRATION')
        needs_ddl = database_function(prefix, apply=False)['status'] == 'MIGRATION_REQUIRED'
        stopped = False
        try:
            if needs_ddl:
                ctl.service.stop()
                if ctl.service.active():
                    raise IncrementalError('SERVICE_NOT_STOPPED_FOR_MIGRATION')
                stopped = True
            report['database'] = database_function(prefix, apply=True)
            report['database_ddl_executed'] = report['database']['ddl_executed']
        finally:
            if needs_ddl and stopped:
                ctl.recover_quote_credentials()
                ctl.service.start()


def migrate_stopped(prefix, report, stopped_migrations):
    for name, migrate in stopped_migrations:
        report[name] = migrate(prefix, apply=True)
        report['database_ddl_executed'] |= report[name]['ddl_executed']


def migrate_installed_release(ctl, prefix, report, stopped_migrations):
    if any(report[name]['status'] not in ('ALREADY_APPLIED', 'NOT_APPLICABLE') for name, _ in stopped_migrations):
        with ctl.lock():
            ctl.ensure_idle()
            ctl.service.stop()
            try:
                if ctl.service.active():raise IncrementalError('SERVICE_NOT_STOPPED_FOR_QA_MIGRATION')
                migrate_stopped(prefix, report, stopped_migrations)
            finally:
                ctl.recover_quote_credentials()
                ctl.service.start()
    ctl.verify_installed()


def stop_boundary_migration(ctl, prefix, before, report, stopped_migrations, attempted, common):
    # Manager owns stop/switch/recovery. Run the migration at its
    # actual stop boundary so the old SQLite writer cannot run
    # again between the copy and the current-pointer switch.
    def migrate_after_stop():
        if attempted:return
        attempted.append(True)
        if ctl.service.active():raise IncrementalError('SERVICE_NOT_STOPPED_FOR_QA_MIGRATION')
        if common.config_fingerprint(prefix / 'config')!=before:raise IncrementalError('CONFIG_CHANGED_BEFORE_QA_MIGRATION')
        migrate_stopped(prefix, report, stopped_migrations)
    return migrate_after_stop


def mount_release(mount_function, bundle, prefix, config_root):
    if mount_function is not None:
        return mount_function()
    command = [sys.executable, '-B', str(Path(bundle) / 'deploy/mount_xunjia.py'), '--apply', '--prefix', str(prefix),'--config-dir',str(config_root)]
    child = subprocess.run(command, capture_output=True, text=True, timeout=180)
    if child.returncode:
        raise IncrementalError('NGINX_MOUNT_FAILED')
    return json.loads(child.stdout)


def apply_locked(ctl, meta, bundle, prefix, current_build, before, config_root, report, migrations,
                 mount_function, common):
    cfg = prefix / 'config'
    if common.config_fingerprint(cfg) != before:
        raise IncrementalError('CONFIG_CHANGED_DURING_CHECK')
    if json.loads((prefix / 'app/VERSION.json').read_text())['build_id'] != current_build:
        raise IncrementalError('INSTALLED_RELEASE_CHANGED_DURING_CHECK')
    result = None
    try:
        if meta.get('independent_upgrade_control'):
            from install_upgrade_control import install as install_control
            report['control'] = install_control(Path(bundle), prefix, config_dir=config_root,
                                                authorization=meta.get('control_authorization'))
            if common.config_fingerprint(cfg) != before:
                raise IncrementalError('CONFIG_CHANGED_BEFORE_MIGRATION')
        # A standalone reply-column migration may restart the current executable.
        # For an explicitly compatible baseline preserve this shorter, established path.
        early_database = False
        if 'database' in migrations:
            allowed = json.loads((Path(bundle)/'VERSION.json').read_text()).get('rollback_compatible_builds')
            early_database = current_build == meta['build_id'] or isinstance(allowed,list) and current_build in allowed
        if early_database:
            migrate_reply_column(ctl, prefix, current_build, before, migrations['database'], report, common)
        # On version changes, all DDL uses Manager's journaled stop boundary.
        # Restarting the old service between DDL and the switch would evade that proof.
        stopped_migrations = [(name, migrate) for name, migrate in migrations.items()
                              if name != 'database' or not early_database]
        if current_build == meta['build_id']:
            migrate_installed_release(ctl, prefix, report, stopped_migrations)
        elif stopped_migrations:
            attempted = []
            result = ctl.install(on_stopped=stop_boundary_migration(ctl, prefix, before, report, stopped_migrations,
                                                                    attempted, common))
            if not attempted:raise IncrementalError('QA_HISTORY_MIGRATION_STOP_BOUNDARY_NOT_REACHED')
        else:
            result = ctl.install()
        after=common.config_fingerprint(cfg)
        if after != before:
            configuration_changed('CONFIG_CHANGED_DURING_UPGRADE',before,after)
        mounted = mount_release(mount_function, bundle, prefix, config_root)
        return {**report, 'status': 'UPGRADE_APPLIED_LOCAL_CHECKS_PASSED', 'application': result,
                'nginx': mounted, 'already_installed': result is None}
    except BaseException:
        # mount_xunjia restores its exact original files on its own failure.
        # Restore only the app release switched by this invocation.
        if result is not None:
            current = ctl.current()
            if current is None or current.name != result['release_id']:
                raise IncrementalError('CONCURRENT_RELEASE_CHANGED_MANUAL_RECOVERY_REQUIRED') from None
            ctl.rollback()
        raise


def deploy(bundle, prefix, *, apply=False, manager_factory=None, mount_function=None, nginx_config=None,
           database_function=None, qa_history_function=None, physical_index_function=None,
           review_schema_function=None, quote_index_function=None):
    meta = checked_capsule()
    require_execution_environment(meta)
    require_trusted_tree(bundle)
    verify_tree(bundle, meta['build_id'], meta['manifest_sha256'])
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(bundle) / 'deploy'))
    import common
    import manager
    import mount_xunjia
    prefix = common.safe_prefix(prefix)
    cfg = prefix / 'config'
    current_build = existing_build(prefix, meta)
    enabled = [name for name, key in MIGRATION_FLAGS if meta.get(key, False)]
    if enabled:
        verify_installed_files(prefix, current_build)
    factory = manager_factory or manager.Manager
    ctl = factory(Path(bundle), prefix)
    plan, config_root, control_plan = preflight_install(ctl, meta, bundle, prefix, current_build, bool(enabled),
                                                        nginx_config, common, mount_xunjia)
    before = common.config_fingerprint(cfg)
    report = {'build_id': meta['build_id'], 'preflight': plan, 'database_ddl_executed': False,
              'config_preserved': True, 'dify_publish_required': True, 'external_live_acceptance': 'NOT_PERFORMED',
              'optional_database_migrations': meta.get('optional_database_migrations', [])}
    if control_plan is not None:
        report['control_compatibility'] = control_plan
    migrations = check_migrations(prefix, report, enabled, {
        'database': database_function, 'qa_history': qa_history_function,
        'physical_index': physical_index_function, 'review_schema': review_schema_function,
        'quote_index': quote_index_function})
    if not apply:
        return {**report, 'status': 'CHECK_PASSED_NO_SERVICE_CHANGES'}
    if not ctl.service.active():
        raise IncrementalError('EXISTING_SERVICE_MUST_BE_RUNNING')
    lockpath = prefix / '.xunjia-incremental.lock'
    fd = os.open(lockpath, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise IncrementalError('INCREMENTAL_ALREADY_RUNNING') from None
        return apply_locked(ctl, meta, bundle, prefix, current_build, before, config_root, report, migrations,
                            mount_function, common)
    finally:
        os.close(fd)

def main():
    os.umask(0o077)
    require_execution_environment(checked_capsule())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--prefix', type=Path, default=Path('/home/xunjia'))
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    if args.apply and (args.prepare_only or args.check):
        raise IncrementalError('CONFLICTING_OPTIONS')
    if args.apply and os.geteuid() != 0:
        raise IncrementalError('ROOT_REQUIRED_FOR_APPLY')
    target = materialize(args.bundle) if args.bundle is not None else prepare_automatic(args.prefix)
    require_trusted_tree(target)
    if args.prepare_only:
        result = {'status': 'PREPARED_NO_SERVICE_CHANGES', 'bundle': str(target), 'build_id': CAPSULE['build_id']}
    else:
        legacy_stage = None
        job_id = Path(__file__).absolute().parent.name
        expected_stage = Path(args.prefix) / 'state/upgrade/jobs' / job_id
        if (args.apply and re.fullmatch('[0-9a-f]{32}',job_id) and Path(__file__).absolute().parent == expected_stage
                and (target/'deploy/upgrade_log_return.py').is_file()):
            sys.path[:0] = [str(target/'app'),str(target/'deploy')]
            try:
                from upgrade_log_return import arm as arm_log_return
                arm_log_return(args.prefix,target,job_id)
            except Exception as exc:
                # Diagnostic delivery cannot stop a business upgrade; the control daemon retries it.
                try:
                    from server.upgrade_control import UpgradeStore
                    from server.upgrade_diagnostics import record_exception
                    record_exception(UpgradeStore(Path(args.prefix)/'state/upgrade'),job_id,'installing',
                                     'UPGRADE_LOG_RETURN_ARM_FAILED',exc)
                except Exception:
                    print(json.dumps({'code':'UPGRADE_LOG_RETURN_ARM_FAILED','error_type':type(exc).__name__}),
                          file=sys.stderr,flush=True)
        if (args.apply and not os.environ.get('XUNJIA_UPGRADE_JOB_ID') and re.fullmatch('[0-9a-f]{32}',job_id)
                and Path(__file__).absolute().parent == expected_stage):
            sys.path[:0] = [str(target/'app'),str(target/'deploy')]
            from upgrade_monitor import arm
            legacy_stage = arm(args.prefix,target,job_id)
            os.environ['XUNJIA_UPGRADE_JOB_ID'] = job_id
        try:
            result = deploy(target, args.prefix, apply=args.apply)
        except BaseException:
            if legacy_stage is not None:
                import common
                common.atomic_json(legacy_stage/'capsule-result.json',{'success':False})
            raise
        if legacy_stage is not None:
            import common
            common.atomic_json(legacy_stage/'capsule-result.json',{'success':True,'build_id':CAPSULE['build_id']})
        result['bundle'] = str(target)
    print(json.dumps(result, ensure_ascii=True))

if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # This capsule must report early failures before any bundle module is
        # available. Never import or change the frozen bootstrap common.py.
        import urllib.error
        kind = next((cls.__name__ for cls in (urllib.error.HTTPError, urllib.error.URLError,
            TimeoutError, PermissionError, FileNotFoundError, OSError, ValueError, RuntimeError)
            if isinstance(exc, cls)), 'Exception')
        deployed_errors = tuple(cls for name in ('common', 'deploy.common')
            if isinstance(cls := getattr(sys.modules.get(name), 'DeployError', None), type))
        raw_code = (str(exc) if type(exc) is globals().get('IncrementalError')
                    else exc.code if isinstance(exc, deployed_errors) else None)
        for name in ('qa_history_migration', 'deploy.qa_history_migration',
                     'physical_thread_migration', 'deploy.physical_thread_migration'):
            module = sys.modules.get(name)
            if type(exc) is getattr(module, 'MigrationError', None) and len(exc.args) == 1:
                candidate = exc.args[0]
                if type(candidate) is str and candidate.partition(':')[0] in module.PUBLIC_ERROR_CODES:
                    raw_code = candidate.partition(':')[0]
                break
        code = raw_code if isinstance(raw_code, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,100}', raw_code) else 'INCREMENTAL_FAILED_' + kind.upper()
        print(json.dumps({'code':code,'error_type':kind,
                          'phase':'installing' if '--apply' in sys.argv else 'preflight'}), file=sys.stderr)
        print(code, file=sys.stderr)
        raise SystemExit(2)
