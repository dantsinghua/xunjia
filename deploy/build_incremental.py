"""Build a self-contained small incremental capsule from verified offline bundles."""
from __future__ import annotations
import argparse
import ast
import base64
import json
import re
from pathlib import Path
import sys
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
import incremental as runtime

SCHEMA_FILES = ('app/server/schema.py', 'sql/oceanbase/001_xunjia_schema_mysql.sql')


OPTIONAL_REPLY_MIGRATION = 'sql/oceanbase/004_message_reply.sql'
QA_HISTORY_MIGRATION = 'sql/oceanbase/005_qa_history.sql'
PHYSICAL_INDEX_MIGRATION = 'sql/oceanbase/006_thread_physical_index.sql'
PHYSICAL_INDEX_SQL = ', KEY idx_xj2_thread_physical (account_uid,peer_uid)'
QUOTE_INDEX_MIGRATION = 'app/collector/migrate_qb_live_indexes.sql'


def compatible_physical_index(source, target):
    """Allow only the reviewed additive non-unique physical-session index."""
    sql = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
    if any(not (Path(root) / name).is_file() for root in (source, target)
           for name in (sql, 'app/server/schema.py', 'app/server/negotiation/schema.py')):
        return False
    before = (Path(source) / sql).read_text(encoding='utf8')
    after = (Path(target) / sql).read_text(encoding='utf8')
    if PHYSICAL_INDEX_SQL in before or after.count(PHYSICAL_INDEX_SQL) != 1:
        return False
    executable = re.sub(r'/\*.*?\*/|--[^\r\n]*', '', after, flags=re.S)
    thread = re.findall(r'CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+xj2_thread\s*\([^;]*;',
                        executable, flags=re.I)
    if len(thread) != 1 or thread[0].count(PHYSICAL_INDEX_SQL) != 1:
        return False
    if after.replace(PHYSICAL_INDEX_SQL, '', 1) != before:
        return False
    wrapper = 'app/server/schema.py'
    if (Path(source) / wrapper).read_bytes() != (Path(target) / wrapper).read_bytes():
        return False
    generator = 'app/server/negotiation/schema.py'
    try:
        old_tree = ast.parse((Path(source) / generator).read_text())
        new_tree = ast.parse((Path(target) / generator).read_text())
    except (OSError, SyntaxError):
        return False
    helpers = [node for node in new_tree.body if isinstance(node, ast.FunctionDef)
               and node.name == 'migrate_physical_thread_index']
    if len(helpers) != 1:
        return False
    new_tree.body.remove(helpers[0])
    added = 0
    for node in ast.walk(new_tree):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'indexes' for t in node.targets):
            if not isinstance(node.value, ast.List):return False
            for entry in list(node.value.elts):
                try:value = ast.literal_eval(entry)
                except (ValueError, TypeError):continue
                if value == ('xj2_thread', 'idx_xj2_thread_physical', 'account_uid,peer_uid'):
                    node.value.elts.remove(entry); added += 1
    return added == 1 and ast.dump(new_tree) == ast.dump(old_tree)

REVIEW_MIGRATION = 'sql/oceanbase/007_review_indexes_quarantine.sql'
REVIEW_TABLE = 'xj2_inbound_quarantine'
REVIEW_KEYS = {'xj2_message': [('idx_xj2_message_target', 'target_id')],
               'xj2_command': [('idx_xj2_cmd_expiry', 'state,expires_at')],
               'xj2_audit': [('idx_xj2_audit_entity', 'owner_id,kind,entity_id')],
               'xj2_session_reset': [('idx_xj2_reset_state', 'state,created_at')]}
REVIEW_TABLE_KEYS = [('idx_xj2_quarantine_owner', 'owner_id,state,created_at'),
                     ('idx_xj2_quarantine_target', 'owner_id,peer_uid,target_event_id')]
RETIRED_KEYS = {'xj2_quote': [('idx_xj2_quote_current', 'member_id,side,revision')],
                'xj2_reply_job': [('idx_xj2_reply_job', 'state,lease_until')]}


def _table_statement(text, table):
    """(start, end) of the single `CREATE TABLE IF NOT EXISTS <table> (...) ENGINE=` body, end at ') ENGINE='."""
    found = [m.start() for m in re.finditer(r'CREATE TABLE IF NOT EXISTS ' + table + r' \(', text)]
    end = text.find(') ENGINE=', found[0]) if len(found) == 1 else -1
    if end < 0 or ';' in text[found[0]:end]:
        return None
    return found[0], end


def _literal(tree, name):
    values = [node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
              and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)]
    try:
        return ast.literal_eval(values[0]) if len(values) == 1 else None
    except (ValueError, TypeError, SyntaxError):
        return None


def compatible_review_schema(source, target):
    """Recognize ONLY the reviewed 007 delta: one quarantine table, six indexes, two retired indexes.

    The baseline 001 DDL with exactly these edits must equal the target byte for
    byte, 007 must carry exactly the target's quarantine DDL, and the generator's
    literal TABLES/index lists must differ by the same objects.
    """
    sql = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
    generator = 'app/server/negotiation/schema.py'
    wrapper = 'app/server/schema.py'
    if any(not (Path(root) / name).is_file() for root in (source, target) for name in (sql, generator, wrapper)):
        return False
    if not (Path(target) / REVIEW_MIGRATION).is_file():
        return False
    if (Path(source) / wrapper).read_bytes() != (Path(target) / wrapper).read_bytes():
        return False
    before = (Path(source) / sql).read_text(encoding='utf8')
    after = (Path(target) / sql).read_text(encoding='utf8')
    if REVIEW_TABLE in before or after.count(REVIEW_TABLE) != 1:
        return False
    expected = before
    for table, keys in (*REVIEW_KEYS.items(), *RETIRED_KEYS.items()):
        span = _table_statement(expected, table)
        if span is None:
            return False
        body = expected[span[0]:span[1]]
        for name, columns in keys:
            clause = ', KEY ' + name + ' (' + columns + ')'
            if table in RETIRED_KEYS:
                if body.count(clause) != 1:
                    return False
                body = body.replace(clause, '')
            else:
                if name in body:
                    return False
                body += clause
        expected = expected[:span[0]] + body + expected[span[1]:]
    span = _table_statement(after, REVIEW_TABLE)
    if span is None:
        return False
    end = after.index(';', span[1]) + 1
    quarantine = after[span[0]:end]
    if not all(', KEY ' + name + ' (' + columns + ')' in quarantine for name, columns in REVIEW_TABLE_KEYS):
        return False
    if after[end:].strip() or expected.rstrip() != after[:span[0]].rstrip():
        return False
    migration = (Path(target) / REVIEW_MIGRATION).read_text(encoding='utf8')
    if ' '.join(re.sub(r'--[^\r\n]*', '', migration).split()) != ' '.join(quarantine.split()):
        return False
    try:
        old_tree = ast.parse((Path(source) / generator).read_text(encoding='utf8'))
        new_tree = ast.parse((Path(target) / generator).read_text(encoding='utf8'))
    except (OSError, SyntaxError, UnicodeError):
        return False
    old_tables, new_tables = _literal(old_tree, 'TABLES'), _literal(new_tree, 'TABLES')
    old_indexes, new_indexes = _literal(old_tree, 'indexes'), _literal(new_tree, 'indexes')
    if not all(isinstance(value, (tuple, list)) for value in (old_tables, new_tables, old_indexes, new_indexes)):
        return False
    added = {(table, name, columns) for table, keys in (*REVIEW_KEYS.items(), (REVIEW_TABLE, REVIEW_TABLE_KEYS))
             for name, columns in keys}
    retired = {(table, name, columns) for table, keys in RETIRED_KEYS.items() for name, columns in keys}
    helpers = [node for node in new_tree.body if isinstance(node, ast.FunctionDef) and node.name == 'migrate_review_schema']
    return (tuple(new_tables) == (*old_tables, REVIEW_TABLE) and len(helpers) == 1
            and len(set(old_indexes)) == len(old_indexes) and len(set(new_indexes)) == len(new_indexes)
            and retired <= set(old_indexes) and not added & set(old_indexes)
            and set(new_indexes) == set(old_indexes) - retired | added)


def compatible_reply_column(source, target, old_files, new_files):
    """Recognize ONLY R6-117's nullable optional column; never execute its DDL.

    Default builds still reject every schema change. The explicit opt-in also
    verifies the generator and exact standalone migration, so it cannot be used
    as a generic permission to delete/change tables, indexes or required columns.
    """
    wrapper = 'app/server/schema.py'
    generator = 'app/server/negotiation/schema.py'
    schema = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
    required = (wrapper, generator, schema)
    if any(name not in old_files or name not in new_files for name in required):
        return False
    if old_files[wrapper] != new_files[wrapper] or OPTIONAL_REPLY_MIGRATION not in new_files:
        return False
    before = (Path(source) / schema).read_text(encoding='utf8')
    after = (Path(target) / schema).read_text(encoding='utf8')
    marker = 'historical INTEGER NOT NULL, reply_json LONGTEXT, UNIQUE(thread_id,event_id)'
    if after.count(marker) != 1 or 'reply_json' in before:
        return False
    table = re.search(r'CREATE TABLE IF NOT EXISTS xj2_message\s*\(.*?;', after, re.S)
    if table is None or marker not in table[0]:
        return False
    if after.replace(marker, 'historical INTEGER NOT NULL, UNIQUE(thread_id,event_id)', 1) != before:
        return False
    old_code = (Path(source) / generator).read_text(encoding='utf8')
    new_code = (Path(target) / generator).read_text(encoding='utf8')
    code_marker = 'historical INTEGER NOT NULL, reply_json {text}, UNIQUE(thread_id,event_id)'
    if new_code.count(code_marker) != 1 or new_code.replace(code_marker,
            'historical INTEGER NOT NULL, UNIQUE(thread_id,event_id)', 1) != old_code:
        return False
    migration = (Path(target) / OPTIONAL_REPLY_MIGRATION).read_text(encoding='utf8')
    statement = ' '.join(re.sub(r'--[^\r\n]*', '', migration).split())
    return statement == 'ALTER TABLE xj2_message ADD COLUMN reply_json LONGTEXT NULL;'

def inspect(root):
    root = Path(root).absolute()
    version = json.loads((root / 'VERSION.json').read_text())
    sha = runtime.digest(root / 'SHA256SUMS.txt')
    names = runtime.verify_tree(root, version['build_id'], sha)
    names['SHA256SUMS.txt'] = sha
    return version, names

def installed_files(files):
    installed_dirs = ('deploy', 'scripts', 'sql', 'dify', 'frontend')
    return {name[4:] if name.startswith('app/') else name: digest
            for name, digest in files.items()
            if name.startswith('app/') or name.partition('/')[0] in installed_dirs or name == 'VERSION.json'}

def _schema_migration(source, target, hashes, files, allow_reply):
    if not any(name not in files or hashes.get(name) != files[name] for name in SCHEMA_FILES):
        return None
    if compatible_physical_index(source, target):
        return 'physical_index'
    if compatible_review_schema(source, target):
        return 'review_schema'
    if allow_reply and compatible_reply_column(source, target, hashes, files):
        return 'optional_reply'
    raise runtime.IncrementalError('SCHEMA_CHANGE_REQUIRES_EXPLICIT_MIGRATION')


def _inspect_baselines(baselines, target, files, allow_reply, authorize_control_bootstrap):
    sources, bootstrap_changes, migrations = [], [], set()
    for source in baselines:
        info, hashes = inspect(source)
        if 'deploy/install_upgrade_control.py' in files:
            from control_contract import check_baseline
            try:
                bootstrap_changes.append(check_baseline(source, target, authorize=authorize_control_bootstrap)['changes'])
            except ValueError as exc:
                raise runtime.IncrementalError(str(exc)) from None
        migrations.add(_schema_migration(source, target, hashes, files, allow_reply))
        sources.append((Path(source), info, hashes))
    return sources, bootstrap_changes, migrations


def _add_bundle_signature(capsule, target, files):
    signature = target / 'config/RELEASE-SIGNATURE.json'
    if signature.is_file():
        record = json.loads(signature.read_text(encoding='ascii'))
        if not isinstance(record, dict) or record.get('sha256sums_sha256') != files['SHA256SUMS.txt']:
            raise runtime.IncrementalError('BUNDLE_SIGNATURE_STALE')
        capsule['bundle_signature'] = record


def _add_upgrade_control(capsule, files, bootstrap_changes):
    for required in ('deploy/upgrade_daemon.py', 'deploy/control_bootstrap.py', 'deploy/upgrade-recovery.html',
                     'deploy/nginx-xunjia-locations.legacy.conf'):
        if required not in files:
            raise runtime.IncrementalError('UPGRADE_CONTROL_IMPLEMENTATION_REQUIRED')
    capsule['independent_upgrade_control'] = True
    from control_contract import merge_authorization
    try:
        authorization = merge_authorization(bootstrap_changes)
    except ValueError as exc:
        raise runtime.IncrementalError(str(exc)) from None
    if authorization:
        # Signed with the capsule: replaces exactly these installed bootstrap digests.
        capsule['control_authorization'] = authorization


def _enable_migration(capsule, key, sources, version, files):
    capsule[key] = True
    if 'installed_files' not in capsule:
        capsule['installed_files'] = {info['build_id']: installed_files(hashes) for _, info, hashes in sources}
        capsule['installed_files'][version['build_id']] = installed_files(files)


def _add_schema_migration(capsule, sources, version, files, name, path, required, **details):
    if any(source not in files for source in required):
        raise runtime.IncrementalError(name.upper() + '_MIGRATION_IMPLEMENTATION_REQUIRED')
    key = name + '_migration'
    _enable_migration(capsule, 'automatic_' + key, sources, version, files)
    capsule[key] = {'path': path, 'automatic': True, 'database': 'xunjia_business', **details}


def _add_migrations(capsule, sources, version, files, migrations, automatic_reply_migration):
    if 'optional_reply' in migrations:
        capsule['optional_database_migrations'] = [{
            'path': OPTIONAL_REPLY_MIGRATION, 'table': 'xj2_message', 'column': 'reply_json',
            'automatic': False, 'restart_required': True,
            'required_for_feature': 'qidian_quoted_reply_context',
            'without_migration': 'existing messages continue; quoted reply context is not stored',
        }]
    if automatic_reply_migration:
        if 'optional_reply' not in migrations or 'deploy/incremental_database.py' not in files:
            raise runtime.IncrementalError('AUTOMATIC_MIGRATION_IMPLEMENTATION_REQUIRED')
        _enable_migration(capsule, 'automatic_reply_migration', sources, version, files)
        capsule['optional_database_migrations'][0]['automatic'] = True
    if QA_HISTORY_MIGRATION in files:
        _add_schema_migration(capsule, sources, version, files, 'qa_history', QA_HISTORY_MIGRATION,
            ('deploy/qa_history_migration.py', 'deploy/database_upgrade.py', 'app/server/qa_history.py'),
            source_retained=True, before_application_switch=True)
    if 'physical_index' in migrations:
        _add_schema_migration(capsule, sources, version, files, 'physical_index', PHYSICAL_INDEX_MIGRATION,
            (PHYSICAL_INDEX_MIGRATION, 'deploy/physical_thread_migration.py', 'app/server/negotiation/schema.py',
             'app/server/db.py'), index='idx_xj2_thread_physical', additive_only=True)
    if 'review_schema' in migrations:
        _add_schema_migration(capsule, sources, version, files, 'review_schema', REVIEW_MIGRATION, (REVIEW_MIGRATION,
            'deploy/physical_thread_migration.py', 'deploy/database_upgrade.py', 'app/server/negotiation/schema.py',
            'app/server/db.py'), table=REVIEW_TABLE, additive_only=False, retired_indexes=sorted(
                name for keys in RETIRED_KEYS.values() for name, _ in keys))
    if QUOTE_INDEX_MIGRATION in files:
        _add_schema_migration(capsule, sources, version, files, 'quote_index', QUOTE_INDEX_MIGRATION,
            (QUOTE_INDEX_MIGRATION, 'deploy/physical_thread_migration.py', 'deploy/database_upgrade.py'),
            table='qb_live_best_quote', additive_only=True)


def _write_capsule(output, capsule, payload):
    template = Path(runtime.__file__).read_text()
    assert template.count('CAPSULE = None') == template.count('PAYLOAD = {}') == 1
    rendered = template.replace('CAPSULE = None', 'CAPSULE = ' + repr(capsule)).replace('PAYLOAD = {}', 'PAYLOAD = ' + repr(payload))
    compile(rendered, str(output), 'exec')
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf8') as stream:
        stream.write(rendered)
    output.chmod(0o700)
    sha = runtime.digest(output)
    output.with_suffix(output.suffix + '.sha256').write_text(sha + '  ' + output.name + '\n')
    return sha


def build(baselines, target, output, *, allow_optional_reply_migration=False, automatic_reply_migration=False,
          release_sequence=None, authorize_control_bootstrap=False):
    target, output = Path(target), Path(output)
    if output.exists() or output.with_suffix(output.suffix + '.sha256').exists():
        raise runtime.IncrementalError('OUTPUT_ALREADY_EXISTS')
    version, files = inspect(target)
    # The installation verifier permits operator files. The distributable
    # target has a separate contract, including files inherited from a base.
    runtime.verify_release_files(files)
    if not baselines:
        raise runtime.IncrementalError('BASELINE_REQUIRED')
    sources, bootstrap_changes, migrations = _inspect_baselines(
        baselines, target, files, allow_optional_reply_migration or automatic_reply_migration,
        authorize_control_bootstrap)
    payload = {}
    for name, sha in files.items():
        if any(hashes.get(name) != sha for _, _, hashes in sources):
            payload[name] = base64.b64encode(zlib.compress((target / name).read_bytes(), 9)).decode('ascii')
    capsule = {'schema': 1, 'build_id': version['build_id'], 'manifest_sha256': files['SHA256SUMS.txt'],
               'baselines': {hashes['SHA256SUMS.txt']: info['build_id'] for _, info, hashes in sources},
               'files': files, 'sizes': {name: (target / name).stat().st_size for name in files}}
    _add_bundle_signature(capsule, target, files)
    if release_sequence is not None:
        if type(release_sequence) is not int or not 1 <= release_sequence < 2 ** 53:
            raise runtime.IncrementalError('RELEASE_SEQUENCE_INVALID')
        # Read by the site verifier from the signed capsule body to refuse downgrades.
        capsule['release_sequence'] = release_sequence
    if 'deploy/install_upgrade_control.py' in files:
        _add_upgrade_control(capsule, files, bootstrap_changes)
    _add_migrations(capsule, sources, version, files, migrations, automatic_reply_migration)
    sha = _write_capsule(output, capsule, payload)
    return {'script': str(output), 'sha256': sha, 'bytes': output.stat().st_size,
            'build_id': version['build_id'], 'changed_files': len(payload), 'reused_files': len(files) - len(payload),
            'supported_baselines': len(capsule['baselines']), 'database_ddl_executed': False}

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, action='append', required=True)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--allow-optional-reply-migration', action='store_true',
                        help='Permit only the reviewed nullable reply_json addition; DDL remains manual')
    parser.add_argument('--automatic-reply-migration', action='store_true',
                        help='Apply the reviewed additive reply_json migration before switching the application')
    parser.add_argument('--authorize-control-bootstrap', action='store_true',
                        help='Reviewed change of the frozen control bootstrap; sites replace only the listed digests')
    parser.add_argument('--release-sequence', type=int,
                        help='Strictly increasing release number; sites refuse capsules not newer than installed')
    args = parser.parse_args()
    print(json.dumps(build(args.base, args.target, args.output,
                           allow_optional_reply_migration=args.allow_optional_reply_migration,
                           automatic_reply_migration=args.automatic_reply_migration,
                           release_sequence=args.release_sequence,
                           authorize_control_bootstrap=args.authorize_control_bootstrap)))
