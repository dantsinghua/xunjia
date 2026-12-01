"""Dify 节点的解码入口，同时保留投影与校验函数的公共导出。"""
from functools import cache
import json
import re
from server.negotiation.model_feedback import (ANALYSIS_ASSOCIATION_CODE, MODEL_CONTRACT_ERRORS, OUTPUT_CONTRACT_MARKER,
                                               reply_correction_feedback, validate_analysis_association_feedback)
from server.negotiation.reply_render import render_reply_plan
from .slot_wire import decode_slot_observation, slot_candidate_index
from .analysis_references import AnalysisAssociationError, analysis_reference_maps, analysis_reference_metadata
from .context_projection import compact_context, validate_output_contract_feedback
from .result_validation import _validate_observation_batch, _validate_result_strict, validate_result
from .output_repair import _decode_evidence_repairs, _decode_text_repair


def _price_expression(value):
    """Map an explicit model-selected spelling; never infer from raw evidence."""
    if not isinstance(value, dict) or not {'basis', 'operation', 'bp'} & set(value):
        return value
    basis = value.get('basis')
    if basis == '中债估值':
        if (set(value) != {'basis', 'operation', 'bp'} or value['operation'] not in ('加', '减')
                or not isinstance(value['bp'], str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value['bp'])):
            raise ValueError('BP expression needs an explicit operation and unsigned decimal string')
        return {'kind': 'YIELD', 'value': ('-' if value['operation'] == '减' else '') + value['bp'],
                'notation': 'CHINABOND_BP'}
    kinds = {'收益率': 'YIELD', '净价': 'NET_PRICE', '全价': 'DIRTY_PRICE', '收益率尾数': 'YIELD',
             'NET_PRICE': 'NET_PRICE', 'DIRTY_PRICE': 'DIRTY_PRICE'}
    if not isinstance(basis, str) or basis not in kinds:
        raise ValueError('Unknown explicit price basis')
    allowed = {'basis', 'value'} | ({'settlement_date'} if kinds[basis] in ('NET_PRICE', 'DIRTY_PRICE') else set())
    if (set(value) - allowed or not isinstance(value.get('value'), str) or not value['value'].strip()
            or ('settlement_date' in value and (not isinstance(value['settlement_date'], str) or not value['settlement_date'].strip()))):
        raise ValueError('Price expression has mixed, missing or unsupported fields')
    if basis == '收益率尾数' and not re.fullmatch(r'[0-9]{2}', value['value']):
        raise ValueError('Yield suffix expression must preserve two digits')
    result = {'kind': kinds[basis], 'value': value['value'],
              'notation': 'YIELD_SUFFIX' if basis == '收益率尾数' else 'ABSOLUTE'}
    if 'settlement_date' in value:
        result['settlement_date'] = value['settlement_date']
    return result


def _has_price_expression(result):
    observations = result.get('observations')
    if not isinstance(observations, list):
        return False
    for observation in observations:
        fields = observation.get('fields') if isinstance(observation, dict) else None
        if not isinstance(fields, list):
            continue
        for field in fields:
            if (isinstance(field, dict) and field.get('field') == 'price' and isinstance(field.get('value'), dict)
                    and {'basis', 'operation', 'bp'} & set(field['value'])):
                return True
    return False


class WireFieldError(ValueError):
    def __init__(self, reason, path):
        super().__init__(reason)
        self.path = path


def _paired_observation(observation):
    if not isinstance(observation, dict) or 'fields' not in observation:
        return observation
    if 'changes' in observation or 'evidence' in observation:
        raise ValueError('Paired fields cannot mix with canonical changes or evidence')
    fields = observation['fields']
    if not isinstance(fields, list) or not 1 <= len(fields) <= 6:
        raise ValueError('Expected a bounded nonempty paired field list')
    changes, evidence = {}, {}
    for index, item in enumerate(fields):
        if not isinstance(item, dict) or set(item) != {'field', 'value', 'evidence'}:
            raise ValueError('Each paired field requires its own value and evidence')
        field = item['field']
        if not isinstance(field, str) or field not in ('price', 'volume_wan', 'assertion', 'validity', 'finality', 'confirmed_day') or field in changes:
            raise ValueError('Paired field name is unknown or repeated')
        try:
            changes[field] = _price_expression(item['value']) if field == 'price' else item['value']
        except ValueError as exc:
            raise WireFieldError(str(exc), 'fields['+str(index)+'].value') from exc
        evidence[field] = item['evidence']
    return {**{key: value for key, value in observation.items() if key != 'fields'},
            'changes': changes, 'evidence': evidence}


def _complete_known_outbound_scopes(result, context):
    """Fill only trusted native-send associations; missing inbound stays an error."""
    known=context.get('known_outbound_scopes',{})
    if not isinstance(known,dict):raise ValueError('Invalid application-owned outbound associations')
    messages={m['message_id']:m for m in context.get('messages',[])}
    members={m['member_id'] for m in context.get('members',[])}
    scopes=result.get('scopes')
    if not isinstance(scopes,dict):return result
    scopes=dict(scopes)
    for ref,expected in known.items():
        message=messages.get(ref)
        if (not message or message.get('direction')!='out' or message.get('historical')
                or not message.get('native_id') or not isinstance(expected,list) or not expected
                or any(not isinstance(mid,str) or mid not in members for mid in expected)
                or len(set(expected))!=len(expected)):
            raise ValueError('Only current known native outbound messages may have application-owned associations')
        if ref in scopes and (not isinstance(scopes[ref],list) or len(scopes[ref])!=len(expected)
                              or set(scopes[ref])!=set(expected)):
            raise ValueError('Model changed an application-owned outbound association')
        scopes[ref]=list(expected)
    return {**result,'scopes':scopes}



def _decode_confirmation_requests(result, context, stage, *, ordinary_analysis_recovery, feedback, output_correction):
    confirmations = result.get('confirmation_requests', [])
    if not confirmations:
        return None
    if stage != 'analysis' or ('validation_feedback' in context and not ordinary_analysis_recovery) or result.get('tool_requests') or result.get('history_requests'):
        raise ValueError('Reference confirmation requires an ordinary final analysis')
    if not isinstance(confirmations, list) or len(confirmations) > 100:
        raise ValueError('Unbounded reference confirmations')
    _validate_result_strict({**result, 'observations': []}, context, stage)
    members = {m['member_id'] for m in context['members']}
    messages = {m['message_id']: m for m in context['messages']}
    pending = []
    for item in confirmations:
        if isinstance(item, dict):
            item = dict(item)
            if not ordinary_analysis_recovery and 'member_id' not in item and len(members) == 1:
                item['member_id'] = next(iter(members))
            inbound = [ref for ref, m in messages.items() if m.get('direction') == 'in' and not m.get('historical')]
            if not ordinary_analysis_recovery and 'source_ids' not in item and len(inbound) == 1:
                item['source_ids'] = inbound
        if (not isinstance(item, dict) or set(item) != {'member_id', 'side', 'source_ids'}
                or item['member_id'] not in members or item['side'] not in ('bid', 'ofr')
                or not isinstance(item['source_ids'], list) or not item['source_ids']
                or any(ref not in messages or messages[ref].get('direction') != 'in'
                       or item['member_id'] not in result['scopes'].get(ref, []) for ref in item['source_ids'])):
            raise ValueError('Reference confirmation needs current same-member inbound sources')
        pending.append({'member_id': item['member_id'], 'side': item['side'],
                        'validation_error': 'REFERENCE_CONFIRMATION_REQUIRED', 'validation_path': 'confirmation_requests'})
    remaining = {k: v for k, v in result.items() if k != 'confirmation_requests'}
    decoded = decode_stage_result(remaining, context, stage)
    blocked = {row['member_id'] for row in pending}
    if any(row.get('member_id') in blocked for row in decoded.get('observations', [])):
        raise ValueError('Unresolved reference cannot also commit price or confirmation for this member')
    return {**decoded, 'observations': decoded.get('observations', []) + pending}


def _decode_reply_plan(result, context, stage, *, ordinary_reply, output_correction, feedback):
    if (not ordinary_reply or result.get('action') not in (None, 'SEND')
            or set(result) - {'schema_version', 'action', 'reply_plan', 'trader_view'}):
        raise ValueError('Reply plan requires an ordinary SEND response without mixed fields')
    if output_correction:
        previous = feedback['previous_output']['reply_plan']
        current = result['reply_plan']
        if (isinstance(current, dict) and (current.get('kind') == 'HANDOFF_NOTICE' or previous.get('kind') == 'HANDOFF_NOTICE')
                and {key: value for key, value in current.items() if key != 'text'} != {key: value for key, value in previous.items() if key != 'text'}):
            raise ValueError('Output-contract correction changed frozen reply fields')
        if (not isinstance(current, dict)
                or ('context_ref' in current) != ('context_ref' in previous)
                or current.get('context_ref') != previous.get('context_ref')
                or current.get('kind') == 'REPLY' and (previous['kind'] != 'REPLY'
                   or current.get('question', 'NONE') != previous.get('question', 'NONE')
                   or feedback['reason_code'] != 'DIFY_MODEL_CONTRACT_BOUNDARY'
                      and current.get('quote_value') != previous['quote_value'])):
            raise ValueError('Output-contract correction changed frozen reply fields')
    proposal = render_reply_plan(context, result['reply_plan'])['proposal']
    return validate_result({**{k: v for k, v in result.items() if k != 'reply_plan'}, 'action': 'SEND', 'proposal': proposal}, context, stage)


def _decode_observation_batch(result, context, stage, *, ordinary_analysis_recovery):
    @cache
    def candidates():
        # Every slot in this result refers to the same fixed stage context.
        return slot_candidate_index(context)

    def decode(observation):
        if not isinstance(observation, dict) or 'slots' not in observation:
            return _paired_observation(observation)
        if ordinary_analysis_recovery and not {'member_id', 'source_ids'} <= set(observation):
            raise ValueError('Association correction needs explicit member and source IDs')
        return decode_slot_observation(observation, context, candidate_index=candidates)

    def error_details(index, observation, exc):
        if not isinstance(observation, dict) or not (isinstance(exc, WireFieldError) or 'slots' in observation):
            return {}
        mid = observation.get('member_id')
        if 'member_id' not in observation and 'meaning' in observation and len(context.get('members', [])) == 1:
            mid = context['members'][0]['member_id']
        path = exc.path if isinstance(exc, WireFieldError) else 'slots'
        return {'member_id': mid, 'side': observation.get('side'), 'validation_path': f'observations[{index}].{path}'}

    return _validate_observation_batch(result, context, stage, decode=decode, error_details=error_details)


def decode_stage_result(result, context, stage):
    """Decode model representations, then retain the original contract gates."""
    if not isinstance(result, dict) or result.get('schema_version') != '2.2':
        raise ValueError('Expected V2.2 result')
    if not isinstance(context, dict) or context.get('schema_version') != '2.2' or context.get('stage') != stage:
        raise ValueError('Wrong stage context')
    feedback = context.get('validation_feedback')
    output_correction = isinstance(feedback, dict) and feedback.get('mode') == 'OUTPUT_CONTRACT'
    ordinary_analysis_recovery = stage == 'analysis' and output_correction
    if output_correction:
        if ordinary_analysis_recovery:
            validate_analysis_association_feedback(feedback)
        elif stage == 'reply':
            validate_output_contract_feedback(feedback)
        else:
            raise ValueError('Invalid output-contract correction stage')
    ordinary_reply = stage == 'reply' and ('validation_feedback' not in context or output_correction)
    if ordinary_analysis_recovery and not result.get('tool_requests') and not result.get('history_requests'):
        _validate_result_strict({**result, 'observations': []}, context, stage)
        # Complete coverage is already required. Validate known native scopes
        # without adopting the helper's filled/reordered copy as a repair.
        _complete_known_outbound_scopes(result, context)
    if (stage == 'analysis' and 'validation_feedback' not in context
            and not result.get('tool_requests') and not result.get('history_requests')):
        result = _complete_known_outbound_scopes(result, context)
    confirmed = _decode_confirmation_requests(
        result, context, stage, ordinary_analysis_recovery=ordinary_analysis_recovery,
        feedback=feedback, output_correction=output_correction)
    if confirmed is not None:
        return confirmed
    if 'evidence_repairs' in result:
        return _decode_evidence_repairs(result, context, stage)
    if 'text_repair' in result:
        return _decode_text_repair(result, context, stage)
    if 'reply_plan' in result:
        return _decode_reply_plan(
            result, context, stage, ordinary_reply=ordinary_reply,
            output_correction=output_correction, feedback=feedback)
    if ordinary_reply and result.get('action') == 'SEND':
        raise ValueError('Current reply flow requires a source-bound reply_plan')
    if _has_price_expression(result) and (stage != 'analysis' or ('validation_feedback' in context and not ordinary_analysis_recovery)
            or result.get('tool_requests') or result.get('history_requests')):
        raise ValueError('Price expressions require an ordinary final analysis response')
    # Full repair responses retain their old path, including backend frozen-
    # field rejection. Never extract a benign patch from an overreaching reply.
    if (context.get('validation_feedback') and not ordinary_analysis_recovery or stage != 'analysis' or result.get('tool_requests')
            or result.get('history_requests') or not isinstance(result.get('observations'), list)):
        return validate_result(result, context, stage)
    return _decode_observation_batch(
        result, context, stage, ordinary_analysis_recovery=ordinary_analysis_recovery)



def decode_model_output(result,context,stage):
    """Carry authentic bounded Code rejections to the matching stage client."""
    feedback=context.get('validation_feedback') if isinstance(context,dict) else None
    ordinary_analysis_recovery=(stage=='analysis' and isinstance(feedback,dict)
                                and feedback.get('mode')=='OUTPUT_CONTRACT')
    if ordinary_analysis_recovery:validate_analysis_association_feedback(feedback)
    if stage=='analysis' and isinstance(context,dict) and ('validation_feedback' not in context or ordinary_analysis_recovery):
        result=analysis_reference_metadata(result,context,encode=False)
    previous=None
    if isinstance(result,dict) and result.get('schema_version')=='2.2' and isinstance(result.get('reply_plan'),dict):
        try:
            candidate=json.dumps({'schema_version':'2.2','reply_plan':result['reply_plan']},
                ensure_ascii=False,allow_nan=False,separators=(',',':'))
            if len(candidate.encode('utf8'))<=6144:previous=json.loads(candidate)
        except (ValueError,TypeError,UnicodeError):pass
    try:return decode_stage_result(result,context,stage)
    except AnalysisAssociationError as exc:
        if stage!='analysis' or feedback is not None and not ordinary_analysis_recovery:raise
        payload={'version':1,'origin':'analysis_associations',
                 'reason_code':ANALYSIS_ASSOCIATION_CODE}
        raise ValueError(OUTPUT_CONTRACT_MARKER+json.dumps(payload,separators=(',',':'))) from exc
    except ValueError as exc:
        feedback=context.get('validation_feedback') if isinstance(context,dict) else None
        if (stage!='reply' or str(exc) not in MODEL_CONTRACT_ERRORS or previous is None
                or feedback is not None and (not isinstance(feedback,dict) or feedback.get('mode')!='OUTPUT_CONTRACT')):
            raise
        try:correction=reply_correction_feedback(MODEL_CONTRACT_ERRORS[str(exc)], previous)
        except ValueError:raise exc
        payload={'version':1,'origin':'render_reply_plan','reason_code':correction['reason_code'],
                 'previous_output':previous}
        encoded=json.dumps(payload,ensure_ascii=False,allow_nan=False,separators=(',',':'))
        if len(encoded.encode('utf8'))>8192:raise exc
        raise ValueError(OUTPUT_CONTRACT_MARKER+encoded) from exc
