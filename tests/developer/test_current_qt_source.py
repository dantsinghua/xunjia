"""Current FIX configuration runs alongside immutable, explicitly retired source files."""
import asyncio
import json
import sqlite3

import pytest

from server import qt_credentials
from server.qt_control import QtControl


def test_retired_input_is_rejected_and_a_maintainer_can_configure_fix(tmp_path):
    old_input=tmp_path/'retired-input.jsonl'
    old_input.write_bytes(b'untouched retired input')
    old_input.chmod(0o600)
    archive=tmp_path/'qt-dialogues.sqlite'
    with sqlite3.connect(archive) as db:
        db.execute('CREATE TABLE retained(id TEXT)')
        db.execute("INSERT INTO retained VALUES('archived')")
    before=archive.read_bytes()
    path=tmp_path/'connection.json'
    path.write_text(json.dumps({'journal_path':str(old_input),'enabled':True,'timezone':'UTC',
                                'source_id':'test','account_owners':{'account':'trader'}}))
    path.chmod(0o600)
    qt=QtControl(path,tmp_path)
    asyncio.run(qt.startup())
    state=qt.status('trader')
    assert state['code']=='QT_FIX_CONFIGURATION_REQUIRED'
    assert state['collector_state']=='configuration_error' and not state['collector_active']
    assert not state['enabled'] and not state['fix_session_connected']
    assert state['qt_account_ids']==['account']
    with pytest.raises(qt_credentials.QtConfigurationError, match='QT_CONFIG_CHANGED_RELOAD'):
        asyncio.run(qt.save('operator',{'expected_revision':'stale'}))
    result=asyncio.run(qt.save('operator',{'expected_revision':state['revision'],'host':'quote.invalid','port':9000,
                                           'username':'test-login','password':'test-only',
                                           'sender_comp_id':'sender','target_comp_id':'receiver'}))
    assert result['mode']=='fix' and result['configured'] and not result['enabled']
    assert qt.status('trader')['qt_account_ids']==['account']
    assert 'journal_path' not in json.loads(path.read_bytes())
    assert old_input.read_bytes()==b'untouched retired input'
    assert archive.read_bytes()==before


def test_existing_fix_book_survives_restart_and_confines_rows_to_owner(tmp_path):
    path=tmp_path/'source.json'
    cfg={**qt_credentials.DEFAULTS,'host':'quote.invalid','port':9000,'sender_comp_id':'sender',
         'target_comp_id':'target','username':'trader','password':'test-only','account_owners':{'acct':'trader'}}
    qt_credentials.write(path,cfg)
    first=QtControl(path,tmp_path)
    asyncio.run(first.startup())
    first._book.ingest_fix({'MsgType':'S','MarketIndicator':'4','QuoteType':'3','OwnQtNO':'acct',
                            'NegotiationID':'n','TransactTime':'20261201-10:00:00','TransType':'N',
                            'SecurityID':'000001','Symbol':'Synthetic','ExDestination':'XCFE',
                            'Operator':'1','Side':'1','BidPx':'2.12','BidPxType':'1'})
    restored=QtControl(path,tmp_path)
    asyncio.run(restored.startup())
    assert len(restored.rows('trader'))==1 and restored.rows('another')==[]
    assert restored.status('trader')['collector_state']=='stopped'
