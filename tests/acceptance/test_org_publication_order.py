"""用旧版 SQLite 快照启动服务，验证跨重启的机构通讯录发布顺序。"""
import pytest

from relay.gateway_paths import CONTRACT
from relay.protocol import envelope
from server.retained_directory import InstitutionDirectory
from tests.cutover.test_org_failure_reporting_contract import directory, good_org


@pytest.mark.parametrize("same_stamp", [False, True], ids=["older-time", "lower-revision"])
@pytest.mark.parametrize("latest,late", [("ready", "error"), ("error", "ready")])
def test_late_publication_cannot_reverse_current_state(directory, same_stamp, latest, late):
    timestamp = directory.now[0]
    path = directory.store.path

    def reopen():
        return InstitutionDirectory(path, directory.keys, clock=lambda: timestamp + 20)

    def publish(store, state, revision, stamp, org=None):
        binding = directory.keys.binding(directory.wb, 'organization')
        payload = {'contract': CONTRACT, 'op': 'organization', 'state': state, 'updated_at': stamp, 'revision': revision}
        if state == 'error':
            payload['error_code'] = 'ORG_PROBE_FAILED'
        else:
            payload['org'] = org if org is not None else good_org(str(revision))
        store.put(envelope(binding, 'manifest', payload, message_id=f'qa-order-{revision}', created_at=timestamp, expires_at=timestamp + 3600))
    publish(reopen(),'ready',1,timestamp,org=good_org('initial'))

    publish(reopen(), latest, 3, timestamp + 10)
    before = reopen().contacts(directory.wb, directory.uid, "synthetic-viewer")
    assert before["org_state"] == latest
    assert before["org"] == good_org("3" if latest == "ready" else "initial")
    publish(reopen(), late, 2, timestamp + (10 if same_stamp else 5))
    book = reopen().contacts(directory.wb, directory.uid, "synthetic-viewer")
    assert book["org_state"] == latest
    if latest == "ready":
        assert book["org"] == good_org("3")
        assert book["org_error"] is None
    else:
        assert book["org_error"] == "ORG_PROBE_FAILED"
        assert book["org"] == good_org("2")
