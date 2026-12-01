"""校验模型结果，保留无法解析或不能关联的事实。"""
import json
from .analysis_references import AnalysisAssociationError


def _validate_request_budget(result, context, stage):
    history = result.get('history_requests', [])
    previous_history = context.get('history_results', [])
    previous_tools = context.get('tool_results', [])
    if not isinstance(history, list) or len(history) > 6:
        raise ValueError('Invalid bounded history requests')
    if not isinstance(previous_history, list) or not isinstance(previous_tools, list):
        raise ValueError('Invalid completed request context')
    requests = result.get('tool_requests', [])
    if not isinstance(requests, list) or len(requests) > 6:
        raise ValueError('Invalid bounded tool requests')
    for request in requests:
        if not isinstance(request, dict) or set(request) != {'name', 'arguments'}:
            raise ValueError('Invalid tool request')
        if request['name'] not in ('bond_info', 'similar_bonds', 'issuer_info', 'bond_calc') or not isinstance(request['arguments'], dict):
            raise ValueError('Only public bond tools are available')
    if history and requests:
        raise ValueError('History and public tools require separate intermediate rounds')
    if len(history) + len(requests) + len(previous_history) + len(previous_tools) > 6:
        raise ValueError('Shared history/public-tool request budget exceeded')
    completed = set()
    anchors = {}
    for previous in previous_history:
        mid, ids = previous['member_id'], previous['message_ids']
        completed.add((mid, tuple(sorted(ids))))
        anchors.setdefault(mid, set()).update(ids)
    if history:
        members = ({m['member_id'] for m in context.get('members', [])}
                   if stage == 'analysis' else {context.get('member_id')})
        for request in history:
            if not isinstance(request, dict) or set(request) != {'member_id', 'message_ids'}:
                raise ValueError('Invalid private history request fields')
            mid, ids = request['member_id'], request['message_ids']
            if not isinstance(mid, str) or not mid or mid not in members:
                raise ValueError('History member is outside the current stage')
            if not isinstance(ids, list) or not 1 <= len(ids) <= 30:
                raise ValueError('History request needs one to thirty explicit anchor IDs')
            if any(not isinstance(value, str) or not value.strip() or len(value) > 160 for value in ids):
                raise ValueError('Invalid explicit history anchor ID')
            if len(set(ids)) != len(ids):
                raise ValueError('History anchor IDs must be unique')
            signature = (mid, tuple(sorted(ids)))
            if signature in completed:
                raise ValueError('Repeated private history request')
            completed.add(signature)
            anchors.setdefault(mid, set()).update(ids)
            if len(anchors[mid]) > 30:
                raise ValueError('Per-member stage history budget exceeded')
    return requests, history


def _check_observation_fields(changes, evidence, messages, known, fields):
    if not isinstance(changes, dict) or not changes or set(changes) - fields or not isinstance(evidence, dict) or set(evidence) != set(changes):
        raise ValueError('Every changed field needs evidence')
    for field, allowed in (('assertion', ('QUOTE', 'INDICATIVE', 'QUESTION', 'REPORTED')),
                           ('validity', ('ACTIVE', 'WITHDRAWN', 'UNCONFIRMED')),
                           ('finality', ('UNKNOWN', 'NEGOTIABLE', 'FINAL'))):
        if field in changes and changes[field] not in allowed:
            raise ValueError('Invalid quotation ' + field)
    for refs in evidence.values():
        if not isinstance(refs, list) or not 1 <= len(refs) <= 30 or any(r not in known for r in refs):
            raise ValueError('Unknown field evidence')
        if not any(r in messages and messages[r].get('direction') == 'in' for r in refs):
            raise ValueError('Field requires current inbound evidence')


def _check_observation_segments(segments, known):
    if not isinstance(segments, list) or not segments:
        raise ValueError('Missing source segments')
    for segment in segments:
        if not isinstance(segment, dict) or set(segment) != {'message_id', 'text'} or segment['message_id'] not in known:
            raise ValueError('Invalid source segment')
        if not isinstance(segment['text'], str) or not segment['text'] or segment['text'] not in known[segment['message_id']]['text']:
            raise ValueError('Segment must be a literal continuous source substring')


def _check_observation_interpretation(observation, changes):
    interpretation = observation['interpretation']
    if not isinstance(interpretation, dict) or set(interpretation) != {'quote_owner', 'intent', 'negotiation_space', 'reason'}:
        raise ValueError('Missing semantic interpretation')
    if interpretation['quote_owner'] != 'COUNTERPARTY' or interpretation['intent'] not in ('QUOTE', 'INDICATIVE', 'QUESTION', 'REPORTED', 'WITHDRAW', 'SETTLEMENT'):
        raise ValueError('Invalid quote ownership or intent')
    if interpretation['intent'] == 'SETTLEMENT' or 'settlement_binding' in observation:
        binding = observation.get('settlement_binding')
        if (interpretation['intent'] != 'SETTLEMENT' or not isinstance(binding, dict)
                or set(binding) != {'command_id', 'quote_revision'}
                or set(changes) != {'price', 'finality'} or changes['finality'] != 'UNKNOWN'):
            raise ValueError('Settlement supplements cannot alter price, quantity or confirmation state')
    if interpretation['negotiation_space'] not in ('FINAL', 'NEGOTIABLE', 'UNKNOWN') or not isinstance(interpretation['reason'], str) or not interpretation['reason'].strip():
        raise ValueError('Missing contextual negotiation-space reason')
    if changes.get('finality') == 'FINAL' and interpretation['negotiation_space'] != 'FINAL':
        raise ValueError('Finality cannot bypass contextual interpretation')


def _check_observation(observation, members, messages, known, fields):
    required = {'member_id', 'side', 'changes', 'evidence', 'segments', 'interpretation'}
    if isinstance(observation, dict) and 'settlement_binding' in observation:
        required.add('settlement_binding')
    if not isinstance(observation, dict) or set(observation) != required:
        raise ValueError('Observation needs facts, field evidence, segments and interpretation')
    if observation['member_id'] not in members or observation['side'] not in ('bid', 'ofr'):
        raise ValueError('Unknown counterparty side')
    changes, evidence = observation['changes'], observation['evidence']
    _check_observation_fields(changes, evidence, messages, known, fields)
    _check_observation_segments(observation['segments'], known)
    _check_observation_interpretation(observation, changes)
    return observation



def _validate_analysis_result(result, context, *, observation_batch=None):
    messages = {m['message_id']: m for m in context['messages']}
    members = {m['member_id']: m for m in context['members']}
    known = dict(messages)
    for member in members.values():
        known.update({m['message_id']: m for m in member.get('context', [])})
    known.update({m['message_id']: m for m in context.get('correction_context', [])})
    corrections = result.get('corrections', [])
    if not isinstance(corrections, list) or len(corrections) > 100:
        raise ValueError('Invalid corrections')
    for correction in corrections:
        if not isinstance(correction, dict) or set(correction) != {'message_id', 'member_ids', 'evidence'}:
            raise ValueError('Invalid correction fields')
        if correction['message_id'] not in known or not isinstance(correction['member_ids'], list) or not correction['member_ids'] or any(m not in members for m in correction['member_ids']):
            raise ValueError('Correction requires supplied same-thread anchors')
        if not isinstance(correction['evidence'], list) or not correction['evidence'] or any(r not in messages or messages[r].get('direction') != 'in' for r in correction['evidence']):
            raise ValueError('Correction requires current inbound clarification')
    scopes = result.get('scopes')
    unresolved = result.get('unresolved', {})
    observations = result.get('observations')
    if not isinstance(scopes, dict) or set(scopes) != set(messages):
        raise ValueError('Every raw message needs an explicit scope')
    if not isinstance(unresolved, dict) or set(unresolved) - set(messages):
        raise ValueError('Invalid unresolved associations')
    for mid, scope in scopes.items():
        unclear = unresolved.get(mid, [])
        if not isinstance(scope, list) or not isinstance(unclear, list) or any(m not in members for m in scope + unclear) or set(scope) & set(unclear):
            raise AnalysisAssociationError('Invalid member association')
    if not isinstance(observations, list) or len(observations) > 100:
        raise ValueError('Invalid observations')
    fields = {'price', 'volume_wan', 'assertion', 'validity', 'finality', 'confirmed_day'}

    def check_observation(observation):
        return _check_observation(observation, members, messages, known, fields)

    if observation_batch is not None:
        return {**result, 'observations': observation_batch(observations, check_observation)}
    for observation in observations:
        check_observation(observation)
    return result


def _validate_reply_result(result):
    action, proposal = result.get('action'), result.get('proposal')
    if action not in ('SEND', 'WAIT', 'HANDOFF'):
        raise ValueError('Invalid reply action')
    if action != 'SEND':
        if proposal is not None:
            raise ValueError('WAIT/HANDOFF cannot contain public text')
        return result
    if not isinstance(proposal, dict) or set(proposal) - {'kind', 'text', 'our_price', 'render_plan'}:
        raise ValueError('Invalid proposal')
    if proposal.get('kind') not in ('REPLY', 'RECONFIRM', 'ASK_VOLUME', 'CLARIFY', 'SOCIAL', 'HANDOFF_NOTICE'):
        raise ValueError('Invalid proposal kind')
    if not isinstance(proposal.get('text'), str) or not 1 <= len(proposal['text']) <= 1500:
        raise ValueError('Missing bounded public text')
    if (proposal['kind'] == 'REPLY') != isinstance(proposal.get('our_price'), dict):
        raise ValueError('Only REPLY requires structured price')
    return result


def _validate_result_strict(result, context, stage, *, observation_batch=None):
    if not isinstance(result, dict) or result.get('schema_version') != '2.2':
        raise ValueError('Expected V2.2 result')
    if not isinstance(context, dict) or context.get('schema_version') != '2.2' or context.get('stage') != stage:
        raise ValueError('Wrong stage context')
    requests, history = _validate_request_budget(result, context, stage)
    if requests or history:
        return result
    if stage == 'analysis':
        return _validate_analysis_result(result, context, observation_batch=observation_batch)
    if stage == 'reply':
        return _validate_reply_result(result)
    raise ValueError('Unknown stage')



def validate_result(result, context, stage):
    if (stage != 'analysis' or not isinstance(result, dict)
            or result.get('tool_requests') or result.get('history_requests') or not isinstance(result.get('observations'), list)):
        return _validate_result_strict(result, context, stage)
    return _validate_observation_batch(result, context, stage)


def _validate_observation_batch(result, context, stage, *, decode=None, error_details=None):
    # Validate the envelope once before isolating observation slots. Preserve
    # every index so Store.accepted/rejected refers to the model's actual item.
    def observe_all(observations, check):
        checked = []
        for index, observation in enumerate(observations):
            try:
                value = decode(observation) if decode is not None else observation
                checked.append(check(value))
            except (ValueError, TypeError, KeyError) as exc:
                # Fixed reasons expose no raw peer text. Preserve the rejection;
                # never silently drop a bad item or claim an empty successful A.
                reason = str(exc) if isinstance(exc, ValueError) else 'Malformed observation structure'
                rejection = {'validation_error': reason}
                if error_details is not None:
                    rejection.update(error_details(index, observation, exc))
                checked.append(rejection)
        return checked

    return _validate_result_strict(result, context, stage, observation_batch=observe_all)


def parse_object(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate field')
            result[key] = value
        return result
    def invalid(value):
        raise ValueError('Nonfinite JSON value')
    if not isinstance(raw, str) or len(raw) > 1024 * 1024:
        raise ValueError('Invalid JSON length')
    raw = raw.strip()
    # Dify 0.15.3's OpenAI-compatible provider serializes reasoning_content
    # into this exact HTML prefix. Consume only that known transport wrapper;
    # arbitrary prose, multiple JSON objects and trailing text still fail.
    reasoning_prefix = '<details style="color:gray;background-color: #f8f8f8;padding: 8px;border-radius: 4px;" open> <summary> Thinking... </summary>'
    if raw.startswith(reasoning_prefix):
        end = raw.find('</details>', len(reasoning_prefix))
        if end < 0:
            raise ValueError('Incomplete provider reasoning wrapper')
        raw = raw[end + len('</details>'):].strip()
    if raw.startswith('```'):
        lines = raw.splitlines()
        if len(lines) < 3 or lines[-1] != '```':
            raise ValueError('Incomplete JSON fence')
        raw = '\n'.join(lines[1:-1])
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)
