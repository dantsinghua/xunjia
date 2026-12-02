"""Build synthetic current-model observations by explicitly selecting existing source slots."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation

from server.negotiation.slots import collect_candidates


def current_slots(context, response):
    candidates=collect_candidates(context)
    model=deepcopy(response)
    model.pop('history_requests',None)
    for i, fact in enumerate(response['observations']):
        changes=fact['changes']; evidence=fact['evidence']; semantic=fact['interpretation']
        fields={}; refs=[]
        for identifiers in evidence.values():
            for ref in identifiers:
                if ref not in refs:refs.append(ref)
        for key in ('price','volume_wan'):
            if key not in changes:continue
            if key=='price':
                price=changes[key]; num=price['value']
                role=price.get('notation')
                if role in (None,'ABSOLUTE'):role=price['kind']
            else:
                num=changes[key];role='QUANTITY'
            possible=[candidate for candidate in candidates
                      if candidate['message_id'] in evidence[key] and role in candidate['roles']]
            def same(candidate):
                def amount(item):
                    value=str(item).lower()
                    if key=='volume_wan':
                        for suffix,multiplier in (('亿',10000),('万',1),('w',1)):
                            if value.endswith(suffix):
                                return Decimal(value[:-len(suffix)]) * multiplier
                    return Decimal(value)
                try:return amount(candidate['value'])==amount(num)
                except (InvalidOperation,TypeError):return candidate['value']==num
            chosen=[candidate for candidate in possible if same(candidate)]
            if len(chosen)!=1:raise AssertionError('fixture needs an explicit unambiguous source candidate')
            fields[key]={'candidate_id':chosen[0]['id'],'role':role}
        model['observations'][i]={'member_id':fact['member_id'],'side':fact['side'],'slots':fields,
            'source_ids':refs,'meaning':{'intent':semantic['intent'],'validity':changes.get('validity','ACTIVE'),
            'negotiation_space':changes.get('finality','UNKNOWN'),'reason':semantic['reason']}}
    return model
