"""Exact Linux process ownership for restart-safe local operations."""
import os
from pathlib import Path


def owner_identity():
    return {'pid': os.getpid(), 'start': Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19],
            'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def owner_state(owner):
    """Unknown identity/read failures are never evidence that a writer ended."""
    if (not isinstance(owner, dict) or type(owner.get('pid')) is not int or owner['pid'] <= 0
            or not isinstance(owner.get('start'), str) or not owner['start'].isdigit()
            or not isinstance(owner.get('boot'), str) or not owner['boot']):return 'unknown'
    try:
        if owner['boot'] != Path('/proc/sys/kernel/random/boot_id').read_text().strip():return 'ended'
        try:fields = Path('/proc', str(owner['pid']), 'stat').read_text().rsplit(')', 1)[1].split()
        except FileNotFoundError:return 'ended'
        return 'ended' if fields[0] == 'Z' or fields[19] != owner['start'] else 'alive'
    except (OSError, ValueError, IndexError):return 'unknown'
