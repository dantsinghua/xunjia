"""提交凭据和时间窗口的正常、失败、重试与边界。"""
import sqlite3

import pytest

from server.bond_lookup import _best
from server.negotiation.prices import LimitPolicy
from server.negotiation.store import Store


def test_cash_audit_and_watermark_share_one_commit_and_replay():
    s=Store('sqlite:///:memory:',initialize=True,allow_unbound_threads=True)
    owner='local'
    group=s.create_group(owner,bond_code='LOCAL.IB',our_side='BUY',target_volume='100',trade_day='2026-11-29',
                         policy=LimitPolicy('ABSOLUTE','2.0'))
    _,thread=s.add_member(owner,group,account_uid='account',peer_uid='peer')
    s.ingest(owner,thread,event_id='private-event',source_seq=1,text='example',trade_day='2026-11-29')
    job=s.claim_analysis(owner,thread,force=True)
    args=(owner,job['analysis_id'],job['lease_token'])
    values=dict(scopes={m['message_id']:[] for m in job['snapshot']['messages']},observations=[],
                repair={'succeeded':False},calculations=[{'status':'CALCULATION_UNAVAILABLE'}])
    with s.db.transaction() as tx:
        tx.execute("""CREATE TRIGGER deny_evidence BEFORE INSERT ON xj2_audit
                      WHEN NEW.kind='cash_conversion_evidence' BEGIN SELECT RAISE(ABORT,'test fault'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        s.commit_analysis(*args,**values)
    with s.db.transaction() as tx:
        assert tx.execute('SELECT analyzed_revision FROM xj2_thread').fetchone()['analyzed_revision']==0
        assert tx.execute('SELECT state FROM xj2_analysis').fetchone()['state']=='RUNNING'
        tx.execute('DROP TRIGGER deny_evidence')
    result=s.commit_analysis(*args,**values)
    assert result['repair']==values['repair'] and result['facts_committed'] is True
    assert s.commit_analysis(*args,**values)==result
    with s.db.transaction(write=False) as tx:
        assert tx.execute("SELECT COUNT(*) AS n FROM xj2_audit WHERE kind='cash_conversion_evidence'").fetchone()['n']==1
        assert tx.execute('SELECT analyzed_revision FROM xj2_thread').fetchone()['analyzed_revision']==1


def test_future_better_quote_does_not_replace_valid_one_at_cutoff():
    context={'as_of':'2026-01-01T09:30:00+08:00','generated_at':'2026-01-01T02:00:00Z','warnings':[]}
    valid=dict(side='bid',status='active',freshness='fresh',yield_pct='2.1',yield_basis='maturity',
               settlement_date='2026-01-02',source_updated_at='2026-01-01T01:30:00Z')
    future={**valid,'yield_pct':'2.0','source_updated_at':'2026-01-01T01:30:01Z'}
    assert _best([future,valid],context)['bid']==valid
    assert [w['code'] for w in context['warnings']]==['QUOTE_AFTER_CUTOFF']
