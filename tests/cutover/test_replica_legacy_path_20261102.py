"""Default shared consumers retain pre-existing path compatibility without opt-in."""
from test_institution_path_contract import pair


def test_unopted_shared_transport_keeps_supported_symlink_data_directory(tmp_path):
    actual = tmp_path / "real-data"
    actual.mkdir()
    alias = tmp_path / "configured-data"
    alias.symlink_to(actual, target_is_directory=True)
    wire, _, service, collector = pair(alias)
    assert collector.publish_event({"event_id": "legacy-event", "peer_id": "peer",
                                    "text": "synthetic legacy body", "direction": "in",
                                    "occurred_at": wire.now, "ext_msg_id": "native-legacy"}) == 1
    rows = service.poll()
    assert len(rows) == 1 and rows[0]["envelope"]["payload"]["text"] == "synthetic legacy body"
    service.ack(rows[0]["source_token"])
