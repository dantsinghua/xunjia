"""构建发给模型的紧凑上下文，并验证上一次输出的反馈。"""
import json
from server.negotiation.model_feedback import validate_analysis_association_feedback, validate_output_contract_feedback
from server.negotiation.reply_render import public_information, reply_requirements
from server.negotiation.slots import collect_candidates, literal_member_hints, window_reference_gaps
from .analysis_references import analysis_reference_metadata


def _quoted_ids(context):
    if context.get('stage') == 'analysis':
        stage_rows = list(context.get('messages', [])) + list(context.get('correction_context', []))
        for member in context.get('members', []):
            stage_rows.extend(member.get('context', []))
    else:
        stage_rows = list(context.get('context', [])) + list(context.get('unresolved_messages', []))
    for history in context.get('history_results', []):
        if isinstance(history, dict):
            stage_rows.extend(history.get('messages', []))
    quoted_ids = {}
    for row in stage_rows:
        if (isinstance(row, dict) and row.get('kind') == 'message' and isinstance(row.get('native_id'), str)
                and isinstance(row.get('message_id'), str)):
            quoted_ids.setdefault(row['native_id'], set()).add(row['message_id'])
    return quoted_ids


def _quoted_reply(reply, quoted_ids, *, production_reply):
    if not isinstance(reply, dict) or reply.get('state') not in ('ok', 'unparsed'):
        return None
    if reply['state'] == 'unparsed':
        return {'text': None, 'text_is_summary': False, 'from': None, 'ts': None}
    source = reply.get('source_text') if isinstance(reply.get('source_text'), str) else None
    summary = reply.get('text') if isinstance(reply.get('text'), str) else None
    view = {'text': source if source is not None else summary,
            'text_is_summary': source is None and summary is not None,
            'from': reply.get('source_direction') if reply.get('source_direction') in ('in', 'out') else None,
            'ts': reply.get('ts') if isinstance(reply.get('ts'), str) else None}
    native = reply.get('source_ext_msg_id')
    targets = quoted_ids.get(native, ()) if isinstance(native, str) else ()
    if not production_reply and len(targets) == 1:
        view['message_id'] = next(iter(targets))
    return view


def _with_quote(row, quoted_ids, *, production_reply, omitted=()):
    view = {key: value for key, value in row.items() if key not in omitted and key not in ('reply', 'reply_json')}
    projected = _quoted_reply(row.get('reply'), quoted_ids, production_reply=production_reply)
    if projected is not None:
        view['reply'] = projected
    return view


def _message_row(row, quoted_ids, *, production_reply):
    omitted = {'content_hash', 'thread_id', 'event_id'}
    if production_reply:
        omitted.update(('message_id', 'native_id', 'target_id', 'source_seq'))
    return _with_quote(row, quoted_ids, production_reply=production_reply, omitted=omitted)


def _evidence_index(member, rows, our_quote):
    loaded = list(dict.fromkeys(row['message_id'] for row in rows))
    if isinstance(our_quote, str):
        try:
            our_quote = json.loads(our_quote)
        except (ValueError, TypeError):
            our_quote = None
    references = []
    our_id = our_quote.get('message_id') if isinstance(our_quote, dict) else None
    our_id = our_id if isinstance(our_id, str) and our_id else None
    if our_id is not None:
        references.append(our_id)
    for quote in member.get('quotes', {}).values():
        for refs in quote.get('evidence', {}).values():
            references.extend(refs)
    return {'member_id': member['member_id'], 'loaded_message_ids': loaded,
            'unloaded_reference_ids': [ref for ref in dict.fromkeys(references) if ref not in loaded],
            'our_quote_message_id': our_id, 'our_quote_loaded': our_id in loaded}



def _project_analysis_candidates(result, context, *, ordinary_analysis_recovery):
    if context.get('validation_feedback') and not ordinary_analysis_recovery:
        return
    if context.get('context_policy_revision') == 'latest_quote_confirmation_v1':
        result['reference_gaps'] = window_reference_gaps(context)
    messages = context.get('messages', [])
    current_ids = {row['message_id'] for row in messages}
    inbound_ids = {row['message_id'] for row in messages if row.get('direction') == 'in'}
    numeric_roles = {'YIELD', 'YIELD_SUFFIX', 'CHINABOND_BP', 'NET_PRICE', 'DIRTY_PRICE', 'QUANTITY'}
    # All spans are extracted and typed. Historical nonnumeric annotations
    # duplicate the intact raw history; only their numeric selections need
    # IDs in the model projection. Current semantic spans remain complete.
    candidates = collect_candidates(context)
    candidates.sort(key=lambda span: span['message_id'] not in current_ids)
    hints = literal_member_hints(context, candidates)
    result['current_member_candidates'] = [{'member_id': member['member_id'], 'bond_code': member.get('bond_code'),
        'candidate_ids': [span['id'] for span in candidates if span['message_id'] in inbound_ids
                         and hints.get(span['id']) == [member['member_id']]]}
        for member in context.get('members', [])]
    result['slot_candidates'] = [{**{key: value for key, value in span.items() if key not in ('lexical', 'value')},
                                  'source_region': 'CURRENT' if span['message_id'] in current_ids else 'HISTORY',
                                  **({'explicit_bond_members': hints[span['id']]} if span['id'] in hints else {})}
                                 for span in candidates
                                 if span['message_id'] in current_ids or numeric_roles.intersection(span['roles'])]


def _scrub_production_reply(result, message):
    for key in ('evidence_index', 'member_id', 'thread_id', 'reconfirm_command_id', 'analysis_tool_source', 'handoff_evidence'):
        result.pop(key, None)
    if isinstance(result.get('current_inbound_message'), dict):
        result['current_inbound_message'] = message(result['current_inbound_message'])
    if isinstance(result.get('unresolved_messages'), list):
        result['unresolved_messages'] = [message(row) for row in result['unresolved_messages']]
    if isinstance(result.get('our_quote'), dict):
        result['our_quote'] = {key: value for key, value in result['our_quote'].items()
                               if key not in ('command_id', 'message_id', 'native_id')}



def _seed_reply_requirements(result, context, *, text_only):
    if context.get('stage') == 'reply' and not text_only:
        result['reply_requirements'] = reply_requirements(context)
        result['public_information_candidates'] = public_information(context)


def _seed_reply_current(result, context, *, production_reply):
    recent = context.get('context', []) + context.get('unresolved_messages', [])
    current = None
    if recent and all(type(row.get('ingest_revision')) is int for row in recent):
        recent = sorted(recent, key=lambda row: row['ingest_revision'])
        if recent[-1].get('direction') == 'in' and not recent[-1].get('historical'):
            current = dict(recent[-1])
    result['current_inbound_message'] = current
    peer_side = {'BUY': 'ofr', 'SELL': 'bid'}.get(context.get('our_side'))
    peer_quote = context.get('quotes', {}).get(peer_side)
    result['current_counterparty_quote'] = dict(peer_quote) if isinstance(peer_quote, dict) else peer_quote
    result['current_member_lots'] = [lot for lot in context.get('group_summary', {}).get('whole_lots', [])
                                     if lot.get('member_id') == context.get('member_id')]
    if not production_reply:
        result['evidence_index'] = [_evidence_index(context, context.get('context', []), context.get('our_quote'))]


def _project_message_collections(result, context, message, with_quote, *, production_reply):
    if 'messages' in context:
        result['messages'] = [message(row) for row in context['messages']]
    if 'correction_context' in context:
        result['correction_context'] = [message(row) for row in context['correction_context']]
    if 'context' in context:
        result['context'] = [message(row) for row in context['context']]
    if production_reply:
        _scrub_production_reply(result, message)
    else:
        if isinstance(result.get('current_inbound_message'), dict):
            result['current_inbound_message'] = with_quote(result['current_inbound_message'])
        for key in ('unresolved_messages', 'handoff_evidence'):
            if isinstance(result.get(key), list):
                result[key] = [with_quote(row) if isinstance(row, dict) else row for row in result[key]]
    if isinstance(result.get('history_results'), list):
        result['history_results'] = [{**history, 'messages': [with_quote(row) if isinstance(row, dict) else row for row in history['messages']]}
                                     if isinstance(history, dict) and isinstance(history.get('messages'), list) else history
                                     for history in result['history_results']]
    if 'members' in context:
        result['members'] = []
        for member in context['members']:
            copy = {key: value for key, value in member.items() if key not in ('group_id', 'thread_id', 'version', 'control_version')}
            copy['context'] = [message(row) for row in member.get('context', [])]
            result['members'].append(copy)


def _apply_output_contract_feedback(result, feedback):
    validate_output_contract_feedback(feedback)
    previous = feedback['previous_output']
    # Hide rejected prose only in this model view. Code and audit still
    # receive the full original feedback/context for every rejection.
    model_plan = dict(previous['reply_plan']); model_plan.pop('text')
    result['validation_feedback'] = {**feedback, 'previous_output': {
        **previous, 'reply_plan': model_plan}}


def compact_context(context):
    """Project model metadata; retain all business text, context rows and facts."""
    feedback = context.get('validation_feedback')
    ordinary_analysis_recovery = (context.get('stage') == 'analysis' and isinstance(feedback, dict)
                                  and feedback.get('mode') == 'OUTPUT_CONTRACT')
    if ordinary_analysis_recovery:
        validate_analysis_association_feedback(feedback)
    text_only = isinstance(feedback, dict) and feedback.get('mode') == 'TEXT_ONLY'
    production_reply = (context.get('stage') == 'reply'
                        and context.get('context_policy_revision') == 'latest_quote_confirmation_v1')
    # A quoted original is context only. The raw seven-key object (native IDs,
    # sender, full source) never reaches the model view; evidence stays text-only.
    quoted_ids = _quoted_ids(context)
    message = lambda row: _message_row(row, quoted_ids, production_reply=production_reply)
    with_quote = lambda row, omitted=(): _with_quote(row, quoted_ids, production_reply=production_reply, omitted=omitted)

    # This is an index of supplied data, not new evidence or a decision. Keep
    # all source facts below so the model and the independent validator can
    # inspect the same complete raw messages and authoritative comparison.
    result = {}
    _seed_reply_requirements(result, context, text_only=text_only)
    if context.get('stage') == 'analysis' and 'messages' in context:
        result['messages'] = context['messages']
    for key in ('tool_results', 'history_results', 'analysis_tool_results', 'analysis_tool_source'):
        if key in context:
            result[key] = context[key]
    if context.get('stage') == 'reply':
        _seed_reply_current(result, context, production_reply=production_reply)
    elif 'members' in context:
        common = context.get('messages', []) + context.get('correction_context', [])
        result['evidence_index'] = [_evidence_index(member, common + member.get('context', []), member.get('our_quote_json'))
                                    for member in context['members']]
    result.update({key: value for key, value in context.items() if key != 'basis'})
    if (context.get('stage') == 'reply' and isinstance(feedback, dict)
            and feedback.get('mode') == 'OUTPUT_CONTRACT'):
        _apply_output_contract_feedback(result, feedback)
    _project_message_collections(result, context, message, with_quote, production_reply=production_reply)
    if context.get('stage') == 'analysis' and (not context.get('validation_feedback') or ordinary_analysis_recovery):
        _project_analysis_candidates(result, context, ordinary_analysis_recovery=ordinary_analysis_recovery)
    _seed_reply_requirements(result, context, text_only=text_only)
    if context.get('stage') == 'analysis' and ('validation_feedback' not in context or ordinary_analysis_recovery):
        result = analysis_reference_metadata(result, context, encode=True, kind='view')
    return result
