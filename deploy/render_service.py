"""Print a dedicated systemd unit for operator review; never install it."""
from pathlib import Path
import argparse,sys


def service_unit_text(prefix, description='Xunjia Agent'):
    return (f'[Unit]\nDescription={description}\nAfter=network-online.target\nWants=network-online.target\n'
            f'[Service]\nType=simple\nUser=xunjia\nGroup=xunjia\nWorkingDirectory={prefix}/app\n'
            f'ExecStartPre=+/usr/bin/python3 -I -B {prefix}/app/deploy/business_access.py {prefix}\n'
            'Environment=XUNJIA_BUSINESS_SERVICE=1\n'
            f'ProtectSystem=strict\nReadWritePaths={prefix}/state {prefix}/config\n'
            f'InaccessiblePaths=-{prefix}/state/upgrade -{prefix}/state/quarantine -{prefix}/state/nginx-mount -{prefix}/control\n'
            f'ExecStart={prefix}/app/deploy/start.sh\nRestart=on-failure\nRestartSec=3\n'
            'UMask=0077\nNoNewPrivileges=true\nPrivateTmp=true\n[Install]\nWantedBy=multi-user.target\n')


if __name__ == '__main__':
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from common import safe_prefix
    p=argparse.ArgumentParser();p.add_argument('--prefix',default='/home/xunjia')
    a=p.parse_args();prefix=safe_prefix(a.prefix)
    if any(c.isspace() for c in str(prefix)):raise SystemExit('Systemd example requires a prefix without whitespace')
    print(service_unit_text(prefix, 'Xunjia Agent (independent of njcb-all)'))
