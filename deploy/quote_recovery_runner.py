"""Child of the root deployment lock holder. Recover only as the business owner."""
import json
import os
from pathlib import Path
import re
import sys


def main():
    source, uid, gid, folder, state = sys.argv[1:]
    if int(uid) == 0 or (os.getuid(), os.geteuid(), os.getgid(), os.getegid()) != (int(uid), int(uid), int(gid), int(gid)):
        raise ValueError('QUOTE_RECOVERY_USER_MISMATCH')
    root = Path(source)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError('QUOTE_RECOVERY_CODE_IDENTITY_MISMATCH')
    sys.path.insert(0, source)
    from server import quote_credentials, quote_deployment
    for module in (quote_credentials, quote_deployment):
        if Path(module.__file__).resolve() != root/'server'/Path(module.__file__).name:
            raise ValueError('QUOTE_RECOVERY_CODE_IDENTITY_MISMATCH')
    result = quote_credentials.recover_for_deployment(Path(folder), state_directory=Path(state))
    print(json.dumps({key: result[key] for key in ('recovered', 'phase', 'revision')}))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        cause = str(getattr(exc, 'code', None) or exc).partition(':')[0]
        # Report only public error codes, never file contents, credentials or vendor responses.
        print(json.dumps({'cause': cause if re.fullmatch('QUOTE_[A-Z0-9_]{1,80}', cause) else 'QUOTE_RECOVERY_CHILD_FAILED'}))
        raise SystemExit(2)
