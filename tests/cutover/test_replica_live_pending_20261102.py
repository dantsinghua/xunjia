"""Opting into body retention must not hide unexpired pending commands."""
import pytest

from test_collector_replica_retention_20261102 import local, receive_command, START, DAY, BODY
from test_collector_replica_retention_boundaries_20261102 import scope


@pytest.mark.parametrize("options", [{}, {"limit": 1}, {"limit": 1, "prioritize_control": True}])
def test_live_pending_command_remains_visible_after_retention_opt_in(local, options):
    received = receive_command(local)
    store = local.port.store
    store.scrub_replica_bodies(owner_scope=scope(store),
        source_deadlines={"command:command-one": START + 7 * DAY}, now=START, limit=20)
    pending = store.pending(local.port.stream, **options)
    assert len(pending) == 1, "retention opt-in hid an authenticated, unexpired pending command"
    assert pending[0]["envelope"]["payload"]["text"] == BODY
    assert pending[0]["source_token"] == received["source_token"]
