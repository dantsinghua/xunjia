"""Durations shown in the message trace, derived solely from persisted evidence."""
import math
from datetime import datetime
from zoneinfo import ZoneInfo


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def stamp(value):
    if _number(value) and value > 0:
        try:
            return datetime.fromtimestamp(value, ZoneInfo('Asia/Shanghai')).isoformat()
        except (OSError, OverflowError, ValueError):
            pass
    return '未记录'


def between(start, end):
    if _number(start) and _number(end) and 0 < start <= end:
        return (end - start) * 1000
    return None


def elapsed(value):
    return round(value, 3) if _number(value) and value >= 0 else None


def display(ms):
    if ms is None:
        return '未记录'
    value, unit = (ms / 1000, '秒') if ms >= 1000 else (ms, '毫秒')
    return f'{value:.3f}'.rstrip('0').rstrip('.') + ' ' + unit


def stage_metrics(repair):
    """A zero repair timer is initialized on every job, even when no repair ran."""
    if not isinstance(repair, dict):
        return {}
    metrics = {}
    initial = elapsed(repair.get('initial_elapsed_ms'))
    if initial is not None and (initial > 0 or repair.get('initial_response') is not None):
        metrics['首轮处理实测'] = initial
    repaired = elapsed(repair.get('repair_elapsed_ms'))
    if repaired is not None and repair.get('attempted') is True:
        metrics['修正处理实测'] = repaired
    return metrics


def native_time(message, commands):
    """Generated outbound rows can store the receipt clock as a missing native time."""
    if message['direction'] == 'out' and message['event_id'].startswith('command:'):
        for command in commands:
            if (message['native_id'] and command['command_id'] == message['event_id'].removeprefix('command:')
                    and command['native_id'] == message['native_id']):
                return command['sent_at']
        return None
    return message['occurred_at']
