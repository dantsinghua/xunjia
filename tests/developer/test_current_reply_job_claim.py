"""Two workers seeing the same expired reply cannot consume the same attempt."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from server.negotiation.engine import Engine
from server.negotiation.store import Store


def runtime(tmp_path):
    store = Store('sqlite:///' + str(tmp_path/'jobs.db'), initialize=True, clock=lambda: 100)
    with store.write('tester') as tx:
        tx.execute("""INSERT INTO xj2_reply_job(job_id,member_id,request_id,basis_json,state,lease_token,
                      lease_until,attempts,result_json,created_at) VALUES('job','member','request','{}','RUNNING','old',90,1,'{}',0)""")
        observed = dict(tx.execute("SELECT * FROM xj2_reply_job WHERE job_id='job'").fetchone())

    commands=SimpleNamespace(_gate=lambda *a,**k:None, _require_reply_lease=lambda *args:None)
    service=SimpleNamespace(store=store,commands_core=commands)
    engine=Engine(service,object(),None)
    engine._reply_due=lambda *args: ({},'REPLY','request',observed)
    engine._reply_context=lambda *args: {}
    return engine, store


def test_racing_expired_observations_issue_one_model_call(tmp_path):
    engine,store=runtime(tmp_path)
    entered,release=Event(),Event()
    calls=[]
    def model(*args,**kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return {'action':'WAIT'}
    engine._tool_call=model
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner=pool.submit(engine.decide_member,'tester','member')
        try:
            assert entered.wait(5)
            assert pool.submit(engine.decide_member,'tester','member').result(timeout=5) is None
        finally:
            release.set()
        assert winner.result(timeout=5)['state']=='WAIT'
    assert len(calls)==1
    with store.db.transaction(write=False) as tx:
        row=tx.execute("SELECT state,attempts FROM xj2_reply_job").fetchone()
        assert (row['state'],row['attempts'])==('DONE',2)
        assert tx.execute("SELECT COUNT(*) FROM xj2_decision").fetchone()[0]==1


@pytest.mark.parametrize('mutation',["state='DONE'","lease_until=101","lease_token='replacement'","attempts=9"])
def test_admission_refuses_stale_state_time_token_budget(tmp_path,mutation):
    engine,store=runtime(tmp_path)
    with store.write('tester') as tx:
        tx.execute('UPDATE xj2_reply_job SET '+mutation)
    engine._tool_call=lambda *args,**kwargs: pytest.fail('obsolete worker reached the model')
    assert engine.decide_member('tester','member') is None


def test_late_wait_does_not_commit_decision_for_replaced_lease(tmp_path):
    engine,store=runtime(tmp_path)
    def late(*args,**kwargs):
        with store.write('tester') as tx:
            tx.execute("UPDATE xj2_reply_job SET lease_token='next'")
        return {'action':'WAIT'}
    engine._tool_call=late
    assert engine.decide_member('tester','member')['state']=='STALE_LEASE'
    with store.db.transaction(write=False) as tx:
        assert tx.execute("SELECT COUNT(*) FROM xj2_decision").fetchone()[0]==0
        assert tx.execute("SELECT lease_token FROM xj2_reply_job").fetchone()[0]=='next'
