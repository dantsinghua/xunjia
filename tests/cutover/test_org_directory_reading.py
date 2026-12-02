"""Independent organization reader/projection gates; synthetic local data only."""
import pytest
from tests.cutover.test_im_catalog_selection import selection


@pytest.mark.parametrize('state',['ready','empty','unreported','error'])
def test_real_signed_contacts_keep_org_state_and_full_pair_in_projection(selection,state):
    s=selection;org={'departments':[{'id':'synthetic-d','parent_id':'','name':'Org A','order':1}],
         'members':[{'uin':'person-a','name':'A','account':'a','department_id':'synthetic-d','order':1}]}
    # Institution organization is shared. Failed/unreported refreshes retain the last good version.
    s['publish']('wb-a','account-a','contacts',extra={'org':org,'org_state':'ready','org_updated_at':s['now']-20})
    s['refresh']()
    extra={'org':org if state=='ready' else {'departments':[],'members':[]},'org_state':state,'org_updated_at':s['now']-10}
    s['publish']('wb-a','account-a','contacts',extra=extra);s['refresh']();calls=list(s['wire'].calls)
    response=s['api'].get('/api/im/contacts');assert response.status_code==200,response.text
    result=response.json()['data'];assert (result['workbench_id'],result['account_uid'])==('wb-a','account-a')
    if state in ('ready','empty'):
        assert result['org']==extra['org'] and result['org_state']==state and result['org_updated_at']==s['now']-10
        assert result['org_error'] is None
    else:
        assert result['org']==org and result['org_state']=='error' and result['org_updated_at']==s['now']-20
        assert result['org_error']=='ORGANIZATION_REFRESH_FAILED'
    other=s['runtime'].directory.contacts('wb-b','account-c','another-owner')
    assert other['org']==result['org'] and other['org_updated_at']==result['org_updated_at']
    assert other['contacts']!=result['contacts'] and s['wire'].calls==calls


@pytest.mark.parametrize('field',['owner_user_id','seal_key_file','uplink_url','downlink_url'])
def test_current_connection_rejects_retired_queue_fields_without_creating_binding(tmp_path,monkeypatch,field):
    """Exercise the actual current configuration API, not a retired constructor."""
    from tests.institution_test_support import build_harness,BASE,YAML,OWNER
    from tests.tls_material import tls_config
    s=build_harness(tmp_path,monkeypatch,configured=False,selected=False)
    try:
        body={'base_url':BASE,'config_yaml':YAML,'expected_revision':'',**tls_config(),field:'retired-value'}
        response=s['api'].put('/api/im/mq-config',json=body)
        assert response.status_code==400, response.text
        assert not s['runtime'].configured
        assert s['repository'].binding_for(OWNER) is None
        assert s['wire'].calls==[]
        assert not s['connection'].exists()
    finally:s['stack'].close()
