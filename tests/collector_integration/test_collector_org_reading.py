"""Integration with the complete pinned Windows collector source."""
import hashlib
from tests.collector_source_support import collector_module
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import pytest
ROOT=Path(__file__).resolve().parents[2]


@pytest.fixture
def reader():
    return collector_module("adapters.qidian.org")


@pytest.fixture
def local_org(tmp_path):
    uid='3000000001'
    org=tmp_path/(uid+'-org.db');people=tmp_path/(uid+'-org-member.db')
    with sqlite3.connect(org) as db:
        db.executescript('CREATE TABLE OrgDepartment(uid TEXT,pid TEXT,name TEXT);CREATE TABLE OrgD2M(did TEXT,mid TEXT,ord INT);CREATE TABLE OrgD2D(did TEXT,ord INT);')
        db.executemany('INSERT INTO OrgDepartment VALUES(?,?,?)',[('desk','0','合成总台'),('team','desk','合成交易组')])
        db.executemany('INSERT INTO OrgD2M VALUES(?,?,?)',[('desk','peer-a',2),('team','peer-a',1)])
        db.executemany('INSERT INTO OrgD2D VALUES(?,?)',[('desk',7),('team',3)])
    with sqlite3.connect(people) as db:
        db.execute('CREATE TABLE OrgMember(uin TEXT,name TEXT,account TEXT)')
        db.executemany('INSERT INTO OrgMember VALUES(?,?,?)',[('peer-a','合成人员甲','synthetic-a'),('peer-b','未分组人员乙','synthetic-b')])
    key=tmp_path/'protected-org-key.bin';key.write_bytes(b'synthetic-only-not-real-password');key.chmod(0o600)
    config=tmp_path/'native.json';config.write_text(json.dumps({'account_uid':uid,'org_password_file':key.name,'org_password_format':'raw'}));config.chmod(0o600)
    return {'source':SimpleNamespace(path=tmp_path/(uid+'.db')),'config':config,'org':org,'people':people,'key':key,'uid':uid}


def test_existing_local_reader_preserves_parent_order_multiple_memberships_and_unassigned_people(reader,local_org):
    s=local_org;before={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in [s['org'],s['people'],s['config'],s['key']]}
    result=reader.read_account_org(s['source'],s['uid'],s['config'],clock=lambda:1000)
    assert result['org_state']=='ready' and result['org_updated_at']==1000 and result['org_error'] is None
    assert result['org']['departments']==[{'id':'desk','parent_id':'','name':'合成总台','order':7},{'id':'team','parent_id':'desk','name':'合成交易组','order':3}]
    members=result['org']['members'];assert len(members)==3
    assert {m['department_id'] for m in members if m['uin']=='peer-a'}=={'desk','team'}
    assert next(m for m in members if m['uin']=='peer-b')['department_id']==''
    assert all(hashlib.sha256(p.read_bytes()).hexdigest()==h for p,h in before.items())


def test_unchanged_native_sources_reuse_cache_without_fabricating_new_report_time(reader,local_org):
    s=local_org;cache={}
    first=reader.read_account_org(s['source'],s['uid'],s['config'],cache=cache,clock=lambda:1000)
    second=reader.read_account_org(s['source'],s['uid'],s['config'],cache=cache,clock=lambda:2000)
    assert first==second and second['org_updated_at']==1000


def test_successfully_read_empty_schema_is_empty_while_legacy_parser_remains_strict(reader,local_org):
    s=local_org
    with sqlite3.connect(s['org']) as db:db.executescript('DELETE FROM OrgD2M;DELETE FROM OrgDepartment;DELETE FROM OrgD2D;')
    with sqlite3.connect(s['people']) as db:db.execute('DELETE FROM OrgMember')
    result=reader.read_account_org(s['source'],s['uid'],s['config'],clock=lambda:1000)
    assert result['org_state']=='empty' and result['org']=={'departments':[],'members':[]}
    with pytest.raises(ValueError):reader.load_org_plain_bytes(s['org'].read_bytes(),s['people'].read_bytes())


def test_no_authorized_org_key_is_unreported_not_an_empty_native_organization(reader,local_org):
    s=local_org;s['config'].write_text(json.dumps({'account_uid':s['uid']}))
    with pytest.raises(reader.OrgReadError) as exc:reader.read_account_org(s['source'],s['uid'],s['config'])
    assert exc.value.state=='unreported' and exc.value.code=='ORG_CREDENTIALS_NOT_CONFIGURED'


@pytest.mark.parametrize('mode',['config-account','source-account','unsafe-key-permissions','bad-encrypted-data','missing-schema'])
def test_invalid_account_credentials_or_sources_never_turn_into_successful_empty_org(reader,local_org,mode):
    s=local_org
    if mode=='config-account':
        cfg=json.loads(s['config'].read_text());cfg['account_uid']='3999999999';s['config'].write_text(json.dumps(cfg))
    if mode=='source-account':s['source']=SimpleNamespace(path=s['org'].parent/'3999999999.db')
    if mode=='unsafe-key-permissions':s['key'].chmod(0o644)
    if mode=='bad-encrypted-data':s['org'].write_bytes(b'bad-encrypted-data'*64)
    if mode=='missing-schema':
        with sqlite3.connect(s['org']) as db:db.execute('DROP TABLE OrgDepartment')
    with pytest.raises(reader.OrgReadError) as exc:reader.read_account_org(s['source'],s['uid'],s['config'])
    assert exc.value.state=='error'
    assert s['key'].read_text() not in str(exc.value)


@pytest.fixture
def native_host_module():
    return collector_module("ossbox.xunjia_v22")


def test_current_bundle_has_no_environment_transport_factory(native_host_module):
    """The installed collector owns configuration; no second factory may survive."""
    assert not hasattr(native_host_module.XunjiaV22Host, 'from_env')
    assert not hasattr(native_host_module.XunjiaV22Host, '_publish_directory')
    manifest=json.loads((ROOT/'deploy/collector-qtrade-v22/manifest.json').read_text())
    assert manifest['transport_contract']=='https-mtls-accesstoken'
    for item in manifest['files']:
        path=ROOT/'deploy/collector-qtrade-v22'/item['delivery_path']
        assert hashlib.sha256(path.read_bytes()).hexdigest()==item['result_sha256']
