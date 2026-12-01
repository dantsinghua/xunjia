"""限定证据与回复文本修订可以触及的字段。"""
import json
from server.negotiation.model_feedback import single_repair_attempt
from server.negotiation.reply_render import render_reply_plan, requested_volume_signature
from .result_validation import _validate_result_strict, validate_result


def _repair_original(context, stage, mode):
    feedback = context.get('validation_feedback')
    if (context.get('schema_version') != '2.2' or context.get('stage') != stage
            or not single_repair_attempt(feedback, mode)):
        raise ValueError('Patch requires the matching single trusted repair attempt')
    original = feedback.get('original_response')
    if not isinstance(original, dict) or original.get('schema_version') != '2.2':
        raise ValueError('Patch requires a trusted original response')
    if original.get('history_requests') or original.get('tool_requests'):
        raise ValueError('Repair cannot retain an intermediate request')
    return feedback, json.loads(json.dumps(original, ensure_ascii=False))


def _allowed_evidence_targets(observations, targets):
    if not isinstance(observations, list) or len(observations) > 100 or not isinstance(targets, list) or not targets:
        raise ValueError('Missing bounded original observations or repair targets')
    allowed = {}
    for target in targets:
        if (not isinstance(target, dict) or type(target.get('index')) is not int
                or not 0 <= target['index'] < len(observations) or target['index'] in allowed):
            raise ValueError('Invalid trusted repair target')
        allowed[target['index']] = target
    return allowed


def _validate_added_price_refs(refs):
    if (not isinstance(refs, list) or any(not isinstance(ref, str) or not ref for ref in refs)
            or len(refs) != len(set(refs))):
        raise ValueError('Invalid explicit added evidence IDs')


def _ensure_price_observation(observation):
    if (not isinstance(observation.get('evidence'), dict)
            or not isinstance(observation['evidence'].get('price'), list)
            or not isinstance(observation.get('segments'), list)):
        raise ValueError('Original target is not a canonical price observation')


def _merge_evidence_additions(observation, refs, segments):
    added = False
    for ref in refs:
        if ref not in observation['evidence']['price']:
            observation['evidence']['price'].append(ref)
            added = True
    segment_keys = set()
    for segment in segments:
        if (not isinstance(segment, dict) or set(segment) != {'message_id', 'text'}
                or not isinstance(segment['message_id'], str) or not isinstance(segment['text'], str)):
            raise ValueError('Invalid explicit added source segment')
        key = (segment['message_id'], segment['text'])
        if key in segment_keys:
            raise ValueError('Repeated added source segment')
        segment_keys.add(key)
        if segment not in observation['segments']:
            observation['segments'].append(segment)
            added = True
    if not added:
        raise ValueError('Evidence patch must add an explicit reference or segment')


def _apply_evidence_patch(patch, observations, allowed, seen, original, context):
    if not isinstance(patch, dict) or set(patch) != {'index', 'add_evidence', 'add_segments'}:
        raise ValueError('Evidence patch only permits explicit additions')
    index = patch['index']
    if type(index) is not int or index not in allowed or index in seen:
        raise ValueError('Evidence patch target is unauthorized or repeated')
    seen.add(index)
    observation, target = observations[index], allowed[index]
    if (not isinstance(observation, dict) or observation.get('member_id') != target.get('member_id')
            or observation.get('side') != target.get('side')):
        raise ValueError('Evidence patch target identity differs from the original')
    additions, segments = patch['add_evidence'], patch['add_segments']
    if not isinstance(additions, dict) or set(additions) - {'price'} or not isinstance(segments, list):
        raise ValueError('Evidence repair only adds price references and source segments')
    refs = additions.get('price', [])
    _validate_added_price_refs(refs)
    _ensure_price_observation(observation)
    _merge_evidence_additions(observation, refs, segments)
    _validate_result_strict({**original, 'observations': [observation]}, context, 'analysis')


def _decode_evidence_repairs(result, context, stage):
    if stage != 'analysis' or set(result) != {'schema_version', 'evidence_repairs'}:
        raise ValueError('Evidence patch cannot contain other response fields')
    feedback, original = _repair_original(context, 'analysis', 'EVIDENCE_ONLY')
    observations, targets = original.get('observations'), feedback.get('targets')
    allowed = _allowed_evidence_targets(observations, targets)
    patches = result['evidence_repairs']
    if not isinstance(patches, list) or not 1 <= len(patches) <= len(allowed):
        raise ValueError('Invalid bounded evidence patches')
    # Preserve every untouched observation, including an earlier rejection
    # sentinel. Revalidating it as fresh model output would rewrite its reason.
    _validate_result_strict({**original, 'observations': []}, context, 'analysis')
    seen = set()
    for patch in patches:
        _apply_evidence_patch(patch, observations, allowed, seen, original, context)
    return original


def _decode_text_repair(result, context, stage):
    if stage != 'reply' or set(result) != {'schema_version', 'text_repair'}:
        raise ValueError('Text patch cannot contain other response fields')
    feedback, original = _repair_original(context, 'reply', 'TEXT_ONLY')
    if feedback.get('reason') not in ('Public yield text differs from validated quote',
                                      'Reply direction differs from our authorized side',
                                      'Reply repeats the last verified native quotation'):
        raise ValueError('Text patch requires a permitted public-text rejection')
    proposal, patch = original.get('proposal'), result['text_repair']
    if original.get('action') != 'SEND' or not isinstance(proposal, dict) or proposal.get('kind') != 'REPLY':
        raise ValueError('Text patch requires the original SEND/REPLY candidate')
    if not isinstance(patch, dict) or set(patch) != {'text'}:
        raise ValueError('Text patch only permits text')
    if not isinstance(proposal.get('render_plan'),dict):
        raise ValueError('Text patch requires a source-bound natural reply plan')
    # Only the literal-slot template changes. Rebind against the frozen
    # application context; no naked-text compatibility branch remains.
    rebuilt=render_reply_plan(context,{**proposal['render_plan'],'text':patch['text']})['proposal']
    def nontext(value):
        value=dict(value);value.pop('text',None)
        if isinstance(value.get('render_plan'),dict):
            value['render_plan']={k:v for k,v in value['render_plan'].items() if k!='text'}
        return value
    if (nontext(rebuilt)!=nontext(proposal)
            or requested_volume_signature(rebuilt)!=requested_volume_signature(proposal)):
        raise ValueError('Text patch changed frozen economic fields')
    original['proposal']=rebuilt
    return validate_result(original, context, 'reply')
