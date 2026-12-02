"""Boundary contracts for the single current collector and quote paths."""
import json
from types import SimpleNamespace

import pytest

from relay.gateway_paths import InstitutionKeys
from relay.protocol import EnvelopeRejected, validate_command
from server.quote_control import QuoteControl
from server.quote_credentials import revision, snapshot
from server.retained_directory import InstitutionDirectory
from server.transports import _Store


KEYS=InstitutionKeys('inst','owner',b'x'*32,b'y'*32)
BINDING=KEYS.binding('desk','account')


def wire():
    return {'business_version':'2.2','source_watermark':0,'account_epoch':0,'peer_id':'peer','command_id':'cmd',
            'account_uid':'account','owner_user_id':'owner','workbench_id':'desk','control_version':1,
            'kind':'send_text','op':'send_text','text':'synthetic','expires_at':10,'transport':'oss',
            'content_hash':'a'*64}


@pytest.mark.parametrize('required', ['business_version','source_watermark','account_epoch','kind','op'])
def test_missing_execution_contract_is_rejected(required):
    current=wire()
    validate_command(current,BINDING)
    del current[required]
    with pytest.raises(EnvelopeRejected):validate_command(current,BINDING)


def test_unrecognized_query_attempt_stays_evidence_only(tmp_path):
    store=_Store(tmp_path/'outbox.db',BINDING)
    with store.db() as db:
        db.execute("INSERT INTO tx_outbox VALUES (?,?,?,?,?,?,?,?)",
                   (store.scope,'cmd','query:91','oss','old','unknown','unconfirmed',5))
    for now in (10,20):
        assert store.claim(wire(),'query','oss',now)['status']=='unknown'
    with store.db() as db:
        assert [tuple(row) for row in db.execute("SELECT op,status,evidence,created FROM tx_outbox")]==[
            ('query:91','unknown','unconfirmed',5)]


def test_unordered_snapshot_stays_archived_until_new_authenticated_fact(tmp_path):
    d=InstitutionDirectory(tmp_path/'directory.db',KEYS,clock=lambda:100)
    d.account=lambda *_args,**_kwargs:{'updated_at':1,'available':True}
    with d.db() as db:
        db.execute("INSERT INTO ip_snapshot VALUES ('organization','institution','organization',4,9,?,'archived')",
                   (json.dumps({'state':'ready','org':{'departments':['archived'],'members':[]}}),))
        db.execute("INSERT INTO ip_directory_error VALUES ('organization','ORG_STALE',9)")
    view=d.contacts('desk','account','user')
    assert view['org_state']=='unreported' and view['org']=={} and view['org_error'] is None
    with d.db() as db:
        assert db.execute('SELECT fingerprint FROM ip_snapshot').fetchone()[0]=='archived'


def test_saved_vendor_session_does_not_enable_retired_manual_login(tmp_path):
    folder=tmp_path/'quote';folder.mkdir(mode=0o700);runtime=tmp_path/'private'
    old=folder/'credentials.json';old.write_text('{"unused":true}');old.chmod(0o600)
    control=SimpleNamespace(directory=folder,runtime_directory=runtime)
    body={'expected_revision':revision(folder,runtime),'cookie':'synthetic','sid':'old','device_id':'old'}
    with pytest.raises(ValueError,match='QUOTE_LOGIN_FIELDS_NOT_SUPPORTED'):
        QuoteControl._revision_check(control,body)
    assert snapshot(folder,runtime)['account']==''
    assert old.read_text()=='{"unused":true}'
