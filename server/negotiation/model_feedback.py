"""服务端和独立 Dify 节点共同校验被拒绝的回复草稿。"""
import json
import re


OUTPUT_CONTRACT_MARKER = 'XUNJIA_OUTPUT_CONTRACT_V1:'
ANALYSIS_ASSOCIATION_CODE = 'DIFY_MODEL_CONTRACT_ANALYSIS_ASSOCIATION'
MODEL_CONTRACT_ERRORS = {
    'Own quote slot repeats or conflicts with an adjacent direction':'DIFY_MODEL_CONTRACT_SLOTS',
    'Economic numbers and facts must use verified slots':'DIFY_MODEL_CONTRACT_SLOTS',
    'Settlement clarification must actually ask for settlement':'DIFY_MODEL_CONTRACT_SLOTS',
    'Cash quote basis prefix conflicts with verified field':'DIFY_MODEL_CONTRACT_SLOTS',
    'Ambiguous adjacent quote direction word':'DIFY_MODEL_CONTRACT_SLOTS',
    'Quote percent suffix conflicts with verified price kind':'DIFY_MODEL_CONTRACT_SLOTS',
    'Quote direction suffix conflicts with verified field':'DIFY_MODEL_CONTRACT_SLOTS',
    'Ambiguous adjacent quote percent component':'DIFY_MODEL_CONTRACT_SLOTS',
    'Ambiguous adjacent quantity unit word':'DIFY_MODEL_CONTRACT_SLOTS',
    'Quantity unit suffix conflicts with verified whole lot':'DIFY_MODEL_CONTRACT_SLOTS',
    'Equivalent fact-macro text exceeds 1500 characters':'DIFY_MODEL_CONTRACT_SLOTS',
    'Public reference is attributed to the wrong speaker':'DIFY_MODEL_CONTRACT_SLOTS',
    'Current quotation cannot be described as historical':'DIFY_MODEL_CONTRACT_SLOTS',
    'Selected quote is outside the authorized final boundary':'DIFY_MODEL_CONTRACT_BOUNDARY',
    'A quote reply must bind its own structured quotation':'DIFY_MODEL_CONTRACT_OWN_QUOTE',
    'Nonquote plan cannot insert an own price':'DIFY_MODEL_CONTRACT_OWN_QUOTE',
    'Public reply exposes private policy or internal context':'DIFY_MODEL_CONTRACT_PUBLIC_SCOPE',
    'Quantity confirmation must explicitly refer to a quotation, not execution':'DIFY_MODEL_CONTRACT_PUBLIC_SCOPE',
    'Reply promises execution or reserves a counterparty lot':'DIFY_MODEL_CONTRACT_PUBLIC_SCOPE',
    'Counterparty reference is not an actual quotation':'DIFY_MODEL_CONTRACT_UNAVAILABLE_FACT_SLOT',
    'Unknown or unavailable public fact slot':'DIFY_MODEL_CONTRACT_UNAVAILABLE_FACT_SLOT',
}


def single_repair_attempt(feedback, mode):
    return (isinstance(feedback, dict) and feedback.get('mode') == mode
            and type(feedback.get('attempt')) is int and feedback['attempt'] == 1
            and type(feedback.get('max_attempts')) is int and feedback['max_attempts'] == 1)


def validate_analysis_association_feedback(feedback):
    if (not single_repair_attempt(feedback, 'OUTPUT_CONTRACT')
            or set(feedback) != {'mode','attempt','max_attempts','reason_code'}
            or feedback.get('reason_code') != ANALYSIS_ASSOCIATION_CODE):
        raise ValueError('Invalid analysis-association correction feedback')


def validate_output_contract_feedback(feedback):
    """Validate private rejected-model syntax only, never facts or permission."""
    if (not single_repair_attempt(feedback, 'OUTPUT_CONTRACT')
            or set(feedback) != {'mode','attempt','max_attempts','reason_code','previous_output'}
            or feedback.get('reason_code') not in MODEL_CONTRACT_ERRORS.values()):
        raise ValueError('Invalid output-contract correction feedback')
    previous=feedback['previous_output']
    if not isinstance(previous,dict) or set(previous)!={'schema_version','reply_plan'} or previous.get('schema_version')!='2.2':
        raise ValueError('Invalid previous model output')
    plan=previous['reply_plan']
    if (not isinstance(plan,dict) or not {'kind','text'}<=set(plan)
            or set(plan)-{'kind','text','quote_value','question','context_ref','acceptance'}
            or plan.get('kind') not in ('REPLY','RECONFIRM','ASK_VOLUME','CLARIFY','SOCIAL','HANDOFF_NOTICE')
            or not isinstance(plan.get('text'),str) or not 1<=len(plan['text'].strip())<=1500):
        raise ValueError('Invalid previous model output')
    if plan['kind']=='REPLY' and 'quote_value' not in plan:raise ValueError('Invalid previous model output')
    if plan['kind']=='HANDOFF_NOTICE':
        if plan.get('acceptance')!={'meaning':'ACCEPTED_CURRENT_QUOTE','source':'LATEST_INBOUND'} or 'quote_value' in plan:raise ValueError('Invalid previous model output')
    elif 'acceptance' in plan:raise ValueError('Invalid previous model output')
    if 'quote_value' in plan and (not isinstance(plan['quote_value'],str)
            or not re.fullmatch(r'-?\d{1,12}(?:\.\d{1,8})?',plan['quote_value'])):
        raise ValueError('Invalid previous model output')
    if ('question' in plan and plan['question'] not in ('NONE','NEGOTIATE','ASK_SETTLEMENT','ASK_CURRENT_QUOTE','ASK_MORE_VOLUME')
            or 'context_ref' in plan and (not isinstance(plan['context_ref'],str) or not re.fullmatch(r'[a-f0-9]{64}',plan['context_ref']))):
        raise ValueError('Invalid previous model output')
    try:size=len(json.dumps(previous,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf8'))
    except (TypeError,ValueError,UnicodeError):raise ValueError('Invalid previous model output') from None
    if size>6144:raise ValueError('Previous model output exceeds correction limit')


def reply_correction_feedback(reason, previous):
    feedback = {'mode': 'OUTPUT_CONTRACT', 'attempt': 1, 'max_attempts': 1,
                'reason_code': reason, 'previous_output': previous}
    validate_output_contract_feedback(feedback)
    return feedback
