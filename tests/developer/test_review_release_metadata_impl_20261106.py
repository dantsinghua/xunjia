def test_incremental_metadata_does_not_repeat_stale_test_or_ddl_claims():
    from scripts.build_verified_update import release_metadata
    prior = {'hotfix': 'tests not run per user request', 'validation': 'see 20261030 evidence',
             'customer_database_ddl_executed_by_installer': 'only with explicit fresh-install --apply',
             'incremental_base_build_id': 'old', 'python': '3.12', 'architectures': ['aarch64']}
    result = release_metadata(prior, build_id='new', source_commit='commit', source_hash='snapshot',
                              base_builds=['base-b', 'base-a'], reference_build='previous',
                              frontend={'version': 'web', 'source_hash': 'web-source'},
                              gate_hash='test-evidence')
    assert 'tests not run' not in str(result) and '20261030' not in str(result)
    assert result['supported_base_build_ids'] == ['base-a', 'base-b']
    assert result['customer_database_ddl_executed_by_installer']['incremental_apply']
    assert result['validation']['result_sha256'] == 'test-evidence'
    assert result['preserved_release_build_id'] == 'previous'
    assert result['python'] == '3.12' and result['architectures'] == ['aarch64']
