"""Private history retrieval must stay scoped, bounded and evidence backed."""
from copy import deepcopy

import pytest

from server.negotiation.prices import LimitPolicy
from server.negotiation.reply_render import render_reply_plan
from tests.cutover.test_production_flow import OWNER, desk, raw
from test_acceptance_contract import current, observation, setup_groups




def scope_only(snapshot):
    return {"schema_version": "2.2", "scopes": {
        m["message_id"]: [p["member_id"] for p in snapshot["members"] if p["bond_code"] in m["text"]]
        for m in snapshot["messages"]}, "observations": [], "unresolved": {}}


def history_desk(desk, count=22):
    app, client, flows, _, _ = desk
    group = setup_groups(desk, stopped=False)["SYN-A"]
    peer = group["peers"][0]
    anchor = next(m for m in app.state.repository.context(OWNER, peer["member_id"]) if m["direction"] == "out")
    assert anchor["native_id"]
    assert client.post("/api/bot/toggle", json={"status": "停止"}).status_code == 200
    flows.analyze = scope_only
    ids = [raw(app, peer["thread_id"], "SYN-A 历史交流", seq=n) for n in range(1, count + 1)]
    app.state.negotiation_engine.run_once()
    default = app.state.repository.context(OWNER, peer["member_id"])
    assert len(default) == 20 and anchor["message_id"] not in {m["message_id"] for m in default}
    return group, peer, anchor, ids


def request(mid, ids):
    return {"schema_version": "2.2", "history_requests": [{"member_id": mid, "message_ids": ids}]}






def scoped_message(store, owner, mid, tid, *, native=True):
    value = store.ingest(owner, tid, event_id="private-anchor", source_seq=99,
        text="PRIVATE_HISTORY_MUST_NOT_LEAK", trade_day="2026-10-17", direction="out",
        native_id="synthetic-private-native" if native else None)
    job = store.claim_analysis(owner, tid, force=True)
    scopes = {m["message_id"]: [mid] for m in job["snapshot"]["messages"]}
    store.commit_analysis(owner, job["analysis_id"], job["lease_token"], scopes=scopes, observations=[])
    return value


@pytest.mark.parametrize('method', ['analyze','decide'])
@pytest.mark.parametrize('requests', [
    [], [{'member_id':'same','message_ids':['window-21']}],
    [{'member_id':'another','message_ids':['native']}],
    [{'member_id':'same','message_ids':[]}],
    [{'member_id':'same','message_ids':['x','x']}],
    [{'member_id':'same','message_ids':[str(i) for i in range(31)]}],
])
def test_private_model_lookup_is_rejected_before_any_additional_read(method, requests):
    from types import SimpleNamespace
    from server.negotiation.engine import Engine
    from server.negotiation.prices import InvalidFact
    calls=[]
    def model(context):
        calls.append(context)
        return {'schema_version':'2.2','history_requests':requests}
    def forbidden(*args, **kw):
        pytest.fail('Private model lookup reached business data')
    client=SimpleNamespace(analyze=model,decide=model)
    service=SimpleNamespace(store=SimpleNamespace(db=SimpleNamespace(transaction=forbidden)), commands_core=None)
    engine=Engine(service,client,tools=SimpleNamespace(invoke=forbidden))
    with pytest.raises(InvalidFact,match='history|History'):
        engine._tool_call(method,{'schema_version':'2.2','stage':'analysis' if method=='analyze' else 'reply'})
    assert len(calls)==1 and 'history_results' not in calls[0]
