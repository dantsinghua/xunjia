"""Private-candidate capacity before lookup/sort/JSON/SQL, no real data or feed."""
from types import SimpleNamespace

import pytest

from server import market, market_cache


def candidates(count):
    floor={'kind':'yield','value':2.1}
    return {f'{i:06d}.IB':floor for i in range(count)}


def test_market_accepts_exactly_100000_valid_candidates_without_silent_truncation():
    floors=candidates(100000)
    floors['NOT-A-CANDIDATE']={}  # Capacity applies to valid private candidates.
    calls=[]
    def lookup(*args,**kwargs):
        codes=kwargs['windcodes'];calls.append((len(codes),'099999.IB' in codes,kwargs['limit']))
        return [],0
    service=market.MarketService(SimpleNamespace(market_overlays=lambda owner:({},floors)),static_lookup=lookup)
    assert service._public_query('synthetic-owner',market.parse_filter({}),limit=1)==([],0)
    assert calls==[(100000,True,1)]


def test_market_rejects_100001_before_private_lookup_sort_or_serialization(monkeypatch):
    floors=candidates(100001);touched=[]
    def forbidden(*args,**kwargs):touched.append(True);raise AssertionError('over-limit processing reached')
    service=market.MarketService(SimpleNamespace(market_overlays=lambda owner:({},floors)),static_lookup=forbidden)
    monkeypatch.setattr(market,'sorted',forbidden,raising=False)
    monkeypatch.setattr(market,'json',SimpleNamespace(dumps=forbidden))
    with pytest.raises(ValueError,match='10万'):
        service._public_query('synthetic-owner',market.parse_filter({}),limit=1)
    assert touched==[]


def test_private_cache_deduplicates_then_accepts_100000_and_keeps_last_candidate(tmp_path,monkeypatch):
    monkeypatch.setattr(market_cache,'_conn',None)
    connection=market_cache.init_db([{'bond_uni_code':'99999','windcode':'099999.IB','sec_name':'末位合成券'}],path=str(tmp_path/'capacity.sqlite'))
    codes=list(candidates(100000));codes.extend([codes[0],codes[-1]])
    encoded=[];dumps=market_cache.json.dumps
    def observed(value,*args,**kwargs):
        encoded.append((len(value),value[0],value[-1]))
        return dumps(value,*args,**kwargs)
    monkeypatch.setattr(market_cache,'json',SimpleNamespace(dumps=observed,loads=market_cache.json.loads))
    try:
        rows,total=market_cache.query_private_static(market.parse_filter({}),{},windcodes=codes,limit=1)
        assert total==1 and len(rows)==1 and rows[0]['static']['windcode']=='099999.IB'
        assert encoded==[(100000,'000000.IB','099999.IB')]
    finally:connection.close()


def test_private_cache_rejects_100001_before_sort_json_filter_or_sql(monkeypatch):
    codes=list(candidates(100001));touched=[]
    def forbidden(*args,**kwargs):touched.append(True);raise AssertionError('over-limit processing reached')
    monkeypatch.setattr(market_cache,'sorted',forbidden,raising=False)
    monkeypatch.setattr(market_cache,'json',SimpleNamespace(dumps=forbidden))
    monkeypatch.setattr(market_cache,'_filter_where',forbidden)
    monkeypatch.setattr(market_cache,'transaction',forbidden)
    with pytest.raises(ValueError,match='10万'):
        market_cache.query_private_static(market.parse_filter({}),{},windcodes=codes,limit=1)
    assert touched==[]
