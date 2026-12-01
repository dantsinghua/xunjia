"""Destination checks for maintainer-entered connection targets.

Only literal addresses and local names are classified; DNS answers are not
resolved here. A sensitive target stays usable when it is the destination
already in effect or listed in the deployment allowlist variable.
"""
from __future__ import annotations
import ipaddress
import os


def sensitive_host(host):
    name=str(host or '').strip().rstrip('.').lower()
    if name.startswith('[') and name.endswith(']'):name=name[1:-1]
    if name=='localhost' or name.endswith('.localhost'):return True
    try:address=ipaddress.ip_address(name)
    except ValueError:return False
    if getattr(address,'ipv4_mapped',None):address=address.ipv4_mapped
    return (address.is_loopback or address.is_link_local or address.is_multicast
            or address.is_unspecified or address.is_reserved)


def allowed_hosts(setting,env=None):
    env=os.environ if env is None else env
    return {item.strip().lower() for item in env.get(setting,'').split(',') if item.strip()}


def check_host(host,current,setting,code,env=None):
    name=str(host or '').strip().lower()
    if not sensitive_host(name):return
    if current and name==str(current).strip().lower():return
    if name in allowed_hosts(setting,env):return
    raise ValueError(code)
