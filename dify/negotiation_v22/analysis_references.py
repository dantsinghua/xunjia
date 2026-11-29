"""Dependency-free Dify Code node: validate, never repair or erase model facts."""
import json
import re
import hashlib
from server.negotiation.slots import window_reference_gaps


from server.negotiation.model_feedback import OUTPUT_CONTRACT_MARKER, validate_analysis_association_feedback


class AnalysisAssociationError(ValueError):
    """Only the strict top-level analysis membership gate emits this type."""


def analysis_reference_maps(context):
    """Snapshot-local metadata only; never infer ownership or load a fact."""
    members=context.get('members',[]);member_ids=[row['member_id'] for row in members]
    if len(set(member_ids))!=len(member_ids):raise ValueError('Duplicate canonical member identity')
    rows=list(context.get('messages',[]))+list(context.get('correction_context',[]))
    for member in members:rows.extend(member.get('context',[]))
    for history in context.get('history_results',[]):rows.extend(history.get('messages',[]))
    records={};message_ids=[]
    def add(identity):
        if isinstance(identity,str) and identity and identity not in message_ids:message_ids.append(identity)
    for row in rows:
        identity=row['message_id'];add(identity)
        if identity in records:
            for field in ('text','direction','ingest_revision','kind','target_id','trade_day'):
                if field in row and field in records[identity] and row[field]!=records[identity][field]:
                    raise ValueError('Conflicting canonical message metadata')
        else:records[identity]=row
        add(row.get('target_id'))
    for member in members:
        for quote in member.get('quotes',{}).values():
            for refs in quote.get('evidence',{}).values():
                for identity in refs:add(identity)
        own=member.get('our_quote_json') or {}
        if isinstance(own,str):
            try:own=json.loads(own)
            except (ValueError,TypeError):own={}
        if isinstance(own,dict):add(own.get('message_id'))
    gaps=window_reference_gaps(context)
    for gap in gaps.values():
        for identity in gap.get('missing_ids',[]):add(identity)
    identity={'thread':context.get('thread_id'),'epoch':context.get('account_epoch'),
              'from':context.get('from_revision'),'through':context.get('through_revision'),
              'members':[{key:row.get(key) for key in ('member_id','bond_code','our_side','trade_day','version','control_version')} for row in members],
              'messages':[{key:row.get(key) for key in ('message_id','ingest_revision','text','direction','kind','target_id','trade_day')} for row in records.values()],
              'references':message_ids}
    namespace=hashlib.sha256(json.dumps(identity,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()[:10]
    reserved=set(message_ids)|set(member_ids)
    def assign(values,prefix):
        table={};number=1
        for value in values:
            while prefix+namespace+'_'+str(number) in reserved:number+=1
            table[value]=prefix+namespace+'_'+str(number);number+=1
        return table
    return {'m':assign(message_ids,'m'),'p':assign(member_ids,'p')}


def analysis_reference_metadata(value,context,*,encode,kind='result'):
    """Transform only enumerated analysis reference fields, never free data."""
    maps=analysis_reference_maps(context);reverse={key:{v:k for k,v in table.items()} for key,table in maps.items()}
    result=json.loads(json.dumps(value,ensure_ascii=False,allow_nan=False))
    def one(item,domain):
        if not isinstance(item,str):raise ValueError('Invalid structured analysis reference')
        if encode:return maps[domain].get(item,item)
        if item in maps[domain]:return item
        if item in reverse[domain]:return reverse[domain][item]
        if re.fullmatch(r'[mp][a-f0-9]{10}_[0-9]+|[mp][0-9]+',item):
            raise ValueError('Unknown snapshot or wrong-kind analysis reference')
        return item  # Canonical identifiers retain their original strict domain.
    def many(items,domain):
        if not isinstance(items,list):raise ValueError('Invalid structured analysis reference list')
        mapped=[one(item,domain) for item in items]
        if not encode and len(set(mapped))!=len(mapped):raise ValueError('Duplicate canonical analysis reference')
        return mapped
    def refs(row,key,domain):
        if key in row:row[key]=one(row[key],domain)
    def lists(row,key,domain):
        if key in row:row[key]=many(row[key],domain)
    def evidence(row,key):
        if key in row:
            if not isinstance(row[key],dict):raise ValueError('Invalid structured analysis evidence')
            row[key]={field:many(ids,'m') for field,ids in row[key].items()}
    def associations(items,key_domain,value_domain):
        if not isinstance(items,dict):raise ValueError('Invalid analysis association dictionary')
        mapped={}
        for key,ids in items.items():
            target=one(key,key_domain)
            if target in mapped:raise ValueError('Duplicate canonical analysis association')
            mapped[target]=many(ids,value_domain)
        return mapped
    def reference_gaps(items):
        mapped = {}
        for identity, row in items.items():
            lists(row, 'source_ids', 'm')
            lists(row, 'missing_ids', 'm')
            mapped[one(identity, 'p')] = row
        return mapped
    if kind=='message_ids':return many(result,'m')
    if kind=='gaps':return reference_gaps(result)
    if kind=='view':
        original_texts=[row.get('text','') for row in context.get('messages',[])+context.get('correction_context',[])]
        for member in context.get('members',[]):original_texts.extend(row.get('text','') for row in member.get('context',[]))
        mentioned={identity for identity in maps['m'] if any(identity in text for text in original_texts)}
        def message(row):
            original=row.get('message_id');refs(row,'message_id','m');refs(row,'target_id','m') if row.get('target_id') else None
            if isinstance(row.get('reply'),dict):refs(row['reply'],'message_id','m')
            if original in mentioned:row['original_reference_id']=original
        for key in ('messages','correction_context','context'):
            for row in result.get(key,[]):message(row)
        for member in result.get('members',[]):
            refs(member,'member_id','p')
            for row in member.get('context',[]):message(row)
        for row in result.get('evidence_index',[]):
            refs(row,'member_id','p');lists(row,'loaded_message_ids','m');lists(row,'unloaded_reference_ids','m')
            if row.get('our_quote_message_id'):refs(row,'our_quote_message_id','m')
        for row in result.get('current_member_candidates',[]):refs(row,'member_id','p')
        for row in result.get('slot_candidates',[]):
            refs(row,'message_id','m');lists(row,'explicit_bond_members','p')
        if 'known_outbound_scopes' in result:result['known_outbound_scopes']=associations(result['known_outbound_scopes'],'m','p')
        if 'reference_gaps' in result:result['reference_gaps']=reference_gaps(result['reference_gaps'])
        for row in result.get('history_results',[]):
            refs(row,'member_id','p');lists(row,'message_ids','m')
            for msg in row.get('messages',[]):message(msg)
        return result
    for key in ('scopes','unresolved'):
        if key in result:result[key]=associations(result[key],'m','p')
    for row in result.get('observations',[]):
        refs(row,'member_id','p');lists(row,'source_ids','m');evidence(row,'evidence')
        for segment in row.get('segments',[]):refs(segment,'message_id','m')
        for field in row.get('fields',[]):lists(field,'evidence','m')
    for row in result.get('confirmation_requests',[]):
        refs(row,'member_id','p');lists(row,'source_ids','m')
    for row in result.get('corrections',[]):
        refs(row,'message_id','m');lists(row,'member_ids','p');lists(row,'evidence','m')
    for row in result.get('history_requests',[]):
        refs(row,'member_id','p');lists(row,'message_ids','m')
    return result
