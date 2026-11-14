"""Submit a local signed ZIP to the existing persistent upgrade supervisor.

Run as root with the installed Python 3.12 environment. --owner must already
be authorized by config/upgrade-channel.json. This command never reads a queue
or executes package code in the terminal process.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
RUNTIME=ROOT/'control/current' if (ROOT/'control/current/server').is_dir() else ROOT/'app' if (ROOT/'app/server').is_dir() else ROOT
sys.path.insert(0,str(RUNTIME))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix',type=Path,required=True)
    parser.add_argument('--package',type=Path,required=True)
    parser.add_argument('--owner',required=True)
    args=parser.parse_args(argv)
    if sys.version_info[:2]!=(3,12):
        parser.exit(2,'UPGRADE_EXECUTION_PYTHON312_REQUIRED\n')
    from server.upgrade_control import UpgradeControl
    try:result=UpgradeControl(args.prefix).submit_signed(args.owner,args.package)
    except (ValueError,OSError) as exc:
        # Fixed local diagnostics only; no package content or credentials.
        code=str(exc) if isinstance(exc,(ValueError,PermissionError)) else type(exc).__name__
        parser.exit(2,code+'\n')
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
