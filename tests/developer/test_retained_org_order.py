from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from relay.gateway_paths import CONTRACT, InstitutionKeys
from relay.institution_directory import InstitutionDirectory
from relay.protocol import ProtocolError
from server.retained_directory import InstitutionDirectory as RetainedDirectory


def publication(revision, state, stamp=100, source="collector"):
    payload = dict(contract=CONTRACT, op="organization", revision=revision,
                   updated_at=stamp, state=state)
    if state == "error":
        payload["error_code"] = "ORG_READ_FAILED"
    else:
        payload["org"] = {"departments": [], "members": []}
    return dict(owner_user_id="owner", account_uid="organization", workbench_id=source,
                kind="manifest", payload=payload)


@pytest.fixture
def identity(tmp_path):
    return tmp_path / "directory.db", InstitutionKeys("institution", "owner", bytes(32), bytes(32))


def stored(directory):
    with directory.db() as db:
        revision = db.execute("SELECT revision FROM ip_snapshot WHERE kind='organization'").fetchone()
        error = db.execute("SELECT code FROM ip_directory_error WHERE kind='organization'").fetchone()
        return revision[0] if revision else None, error[0] if error else None


def test_two_instances_delayed_success_advances_data_without_clearing_error(identity):
    first = RetainedDirectory(*identity)
    second = RetainedDirectory(*identity)
    first.put(publication(16, "ready"))
    attempted = Event()
    original = second.db

    @contextmanager
    def observed_connection():
        with original() as db:
            db.set_trace_callback(lambda sql: attempted.set() if sql == "BEGIN IMMEDIATE" else None)
            yield db

    second.db = observed_connection
    first_connection = first.db

    @contextmanager
    def hold_before_commit():
        with first_connection() as db:
            yield db
            # first.put has written error 18 but has not committed yet.
            futures.append(pool.submit(second.put, publication(17, "ready")))
            assert attempted.wait(3)

    futures = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        first.db = hold_before_commit
        first.put(publication(18, "error"))
        first.db = first_connection
        futures[0].result(timeout=5)
    reopened = RetainedDirectory(*identity)
    assert stored(reopened) == (17, "ORG_READ_FAILED")
    reopened.put(publication(19, "ready"))
    assert stored(first) == (19, None)


def test_persisted_success_and_error_keep_order_across_reopen_until_newer_recovery(identity):
    legacy = RetainedDirectory(*identity)
    legacy.put(publication(3, "ready"))
    legacy.put(publication(4, "error", stamp=101))
    current = RetainedDirectory(*identity)
    current.put(publication(9, "ready", stamp=99))
    assert stored(current) == (3, "ORG_READ_FAILED")
    current.put(publication(5, "ready", stamp=102))
    assert stored(current) == (5, None)
    with pytest.raises(ProtocolError, match="DIRECTORY_REVISION_CONFLICT"):
        current.put(publication(500, "error", stamp=102, source="another"))
    assert stored(current) == (5, None)


@pytest.mark.parametrize("same_time", [False, True])
def test_current_order_survives_restart_with_older_success_and_untrusted_archive(identity, same_time):
    import json

    legacy = RetainedDirectory(*identity)
    prior = publication(16, "ready", stamp=100 if same_time else 98)
    error = publication(18, "error")
    legacy.put(prior)
    legacy.put(error)
    with legacy.db() as db:
        for state, path, message in [
            ("APPLIED", "xj_org_v1", prior),
            ("APPLIED", "xj_org_v1", error),
            ("QUARANTINED", "xj_org_v1", publication(90, "error", stamp=120)),
            ("APPLIED", "another_path", publication(91, "error", stamp=121)),
        ]:
            seq = db.execute("INSERT INTO ip_input(path,state,at) VALUES(?,?,?)",
                             (path, state, 200)).lastrowid
            db.execute("INSERT INTO ip_input_data VALUES(?,?)", (seq, json.dumps(message)))

    upgraded = RetainedDirectory(*identity)
    upgraded.put(publication(17, "ready", stamp=100 if same_time else 99))
    assert stored(upgraded) == (17, "ORG_READ_FAILED")
    reopened = RetainedDirectory(*identity)
    reopened.put(publication(19, "ready", stamp=101))
    assert stored(reopened) == (19, None)


def test_missing_latest_archive_never_seeds_order_from_older_error(identity):
    import json

    legacy = InstitutionDirectory(*identity)
    legacy.put(publication(1, "ready", stamp=90))
    legacy.put(publication(2, "error", stamp=95))
    with legacy.db() as db:
        db.execute("CREATE TABLE ip_input_data(seq INTEGER PRIMARY KEY,body TEXT NOT NULL)")
        db.executemany("INSERT INTO ip_input(seq,path,state) VALUES(?,'xj_org_v1','APPLIED')",
                       [(1,), (2,)])
        db.execute("INSERT INTO ip_input_data VALUES(1,?)",
                   (json.dumps(publication(80, "error", stamp=180)),))
    upgraded = RetainedDirectory(*identity)
    assert stored(upgraded) == (1, "ORG_READ_FAILED")

    with upgraded.db() as db:
        assert upgraded._organization_rows(db) == (None, None)
    upgraded.put(publication(3, "ready", stamp=100))
    assert stored(upgraded) == (3, None)
