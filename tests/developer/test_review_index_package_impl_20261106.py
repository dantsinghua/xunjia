from deploy import build_incremental as builder


def test_only_reviewed_physical_index_change_is_allowed(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    relative = 'sql/oceanbase/001_xunjia_schema_mysql.sql'
    before = 'CREATE TABLE IF NOT EXISTS xj2_thread (thread_id VARCHAR(64), UNIQUE(owner_id,workbench_id,account_uid,peer_uid));'
    after = before.replace('peer_uid))', 'peer_uid), KEY idx_xj2_thread_physical (account_uid,peer_uid))')
    for root, text in ((old, before), (new, after)):
        p = root / relative; p.parent.mkdir(parents=True); p.write_text(text)
        q = root / 'app/server/schema.py'; q.parent.mkdir(parents=True); q.write_text('unchanged')
        generator = root / 'app/server/negotiation/schema.py'; generator.parent.mkdir()
        generator.write_text('def statements():\n    indexes = []\n    return indexes\n' if root == old else
            'def migrate_physical_thread_index(tx, apply=False):\n    pass\n\ndef statements():\n    indexes = [("xj2_thread", "idx_xj2_thread_physical", "account_uid,peer_uid")]\n    return indexes\n')
    assert builder.compatible_physical_index(old, new)
    (new / relative).write_text(after + '\nDROP TABLE xj2_command;')
    assert not builder.compatible_physical_index(old, new)


def test_old_schema_with_same_index_is_not_a_new_migration(tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    for root in (old, new):
        p = root / 'sql/oceanbase/001_xunjia_schema_mysql.sql'; p.parent.mkdir(parents=True)
        p.write_text('UNIQUE(owner_id,workbench_id,account_uid,peer_uid), KEY idx_xj2_thread_physical (account_uid,peer_uid)')
        q = root / 'app/server/schema.py'; q.parent.mkdir(parents=True); q.write_text('unchanged')
    assert not builder.compatible_physical_index(old, new)
