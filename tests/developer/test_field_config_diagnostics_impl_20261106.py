import json
from pathlib import Path

import pytest

from deploy import incremental
from server.upgrade_diagnostics import _log_metadata


def test_config_summary_exposes_paths_and_categories_not_values():
    before = {'auth.json': {'sha256': 'secret-before', 'mode': 0o600}, 'old': {'link': 'private-old'}}
    after = {'auth.json': {'sha256': 'secret-after', 'mode': 0o400},
             '.institution.json.transition.lock': {'sha256': 'empty-hash', 'mode': 0o600}}
    result = incremental.config_changes(before, after)
    assert result['total'] == 3 and result['omitted'] == 0
    assert {row['path'] for row in result['entries']} == set(before) | set(after)
    assert next(row for row in result['entries'] if row['path'] == 'auth.json')['fields'] == ['content', 'permissions']
    assert not any(secret in json.dumps(result) for secret in ('secret-before', 'secret-after', 'private-old', 'empty-hash'))


def test_public_log_preserves_safe_config_difference():
    changes = {'entries': [{'path': '.institution.json.transition.lock', 'change': 'added', 'fields': []}],
               'total': 1, 'omitted': 0}
    value = _log_metadata({'code': 'CONFIG_CHANGED_DURING_UPGRADE', 'phase': 'checking',
                           'config_changes': changes}, ())
    assert value['code'] == 'CONFIG_CHANGED_DURING_UPGRADE'
    assert value['config_changes'] == changes


@pytest.mark.parametrize('name', ['../private', '/etc/shadow', 'a\\b', 'bad\nname'])
def test_public_log_rejects_unsafe_config_paths(name):
    value = _log_metadata({'config_changes': {'entries': [{'path': name, 'change': 'added', 'fields': []}],
                                             'total': 1, 'omitted': 0}}, ())
    assert name not in json.dumps(value)


def test_pending_institution_transaction_is_readonly_rejected(tmp_path):
    path = tmp_path / 'config/institution.json'; path.parent.mkdir()
    path.write_text('{}')
    journal = path.with_name('.institution.json.transition.json'); journal.write_text('private journal content')
    with pytest.raises(ValueError, match='INSTITUTION_CONFIG_RECOVERY_REQUIRED'):
        incremental.check_institution_transaction({'XUNJIA_INSTITUTION_CONFIG': str(path)})
    assert journal.read_text() == 'private journal content'
    assert sorted(p.name for p in path.parent.iterdir()) == ['.institution.json.transition.json', 'institution.json']
