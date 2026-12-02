#!/usr/bin/env bash
set -eu
here="$(cd "$(dirname "$0")" && pwd -P)"
exec "$here/../../venv/bin/python" -I -B "$here/fixed_login.py" "$@"
