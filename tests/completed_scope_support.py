"""Post-handshake fixture for physical-owner race tests, never a real selector.

These tests target SQL locking and retained command fences. The authenticated
collector negotiation itself is covered by cross_consumer_claim_support. Seed
only a completed synthetic handoff instead of pretending an obsolete Runtime
without a claims protocol is a production collector.
"""
import json
import uuid
from server.fresh_state import clear_workspace
from server.institution_selection import InstitutionSelection

class CompletedScopeSelection:
    def __init__(self,store):self.store=store
    def select(self,owner,body):
        wb,uid=body['workbench_id'],body['account_uid']
        with self.store.write(owner) as tx:
            old=tx.execute('SELECT * FROM xj2_binding WHERE owner_id=?',(owner,)).fetchone()
            assert (old['version'] if old else 0)==body['expected_version']
            occupant=tx.execute('SELECT owner_id FROM xj2_binding WHERE account_uid=?',(uid,)).fetchone()
            assert not occupant or occupant['owner_id']==owner
            before=json.loads(old['config_json']) if old else {}
            if old:clear_workspace(tx,owner,clock=self.store.clock)
            prefs={'context_id':uuid.uuid4().hex,'context_version':before.get('context_version',0)+1,
                   'context_ready':True,'context_epoch':0}
            InstitutionSelection._reserve(tx,owner,wb,uid,old,old is not None,prefs)
        return self.store.binding_for(owner)
