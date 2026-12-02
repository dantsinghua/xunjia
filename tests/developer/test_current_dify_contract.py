"""A/B model input accepts only the current wire format and rejects retired routes."""
import pytest

from dify.negotiation_v22.context_projection import compact_context
from dify.negotiation_v22.node_code import decode_stage_result
from dify.negotiation_v22.build import exports
from pathlib import Path


def context():
    return {'schema_version':'2.2','stage':'analysis',
            'messages':[{'message_id':'m','direction':'in','text':'synthetic','historical':False}],
            'members':[{'member_id':'p','our_side':'BUY','context':[]}]}


def test_production_confirmation_records_gap_without_retrieving_private_history():
    current=context()
    packet={'schema_version':'2.2','scopes':{'m':['p']},'observations':[],
            'confirmation_requests':[{'member_id':'p','side':'ofr','source_ids':['m']}]}
    result=decode_stage_result(packet,current,'analysis')
    assert result['observations']==[{'member_id':'p','side':'ofr','validation_error':'REFERENCE_CONFIRMATION_REQUIRED','validation_path':'confirmation_requests'}]


def test_unbound_price_fields_are_rejected_individually():
    obs={'member_id':'p','fields':[{'field':'price','value':{'basis':'收益率','value':'2.10'},'evidence':['m']}]}
    packet={'schema_version':'2.2','scopes':{'m':['p']},'observations':[obs]}
    result=decode_stage_result(packet,context(),'analysis')
    rejected,=result['observations']
    assert rejected['member_id']=='p' and rejected['validation_error']
    assert 'changes' not in rejected


def test_private_history_input_is_not_a_supported_tool():
    current=context()
    packet={'schema_version':'2.2','history_requests':[{'member_id':'p','message_ids':['m']}]}
    with pytest.raises(ValueError,match='Private model history'):
        decode_stage_result(packet,current,'analysis')
    for obsolete in ({'context_policy_revision':'explicit_anchors_v0'},{'history_results':[]}):
        with pytest.raises(ValueError,match='Unsupported context policy'):
            compact_context({**current,**obsolete})


def test_checked_in_contracts_render_from_current_sources():
    root=Path(__file__).resolve().parents[2]
    generated=exports()
    assert len(generated)==6
    assert all((root/name).read_text()==contents for name,contents in generated.items())
