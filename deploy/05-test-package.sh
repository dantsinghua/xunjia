#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
PY="${XUNJIA_QA_PYTHON:-$(command -v python3.12 || true)}"
if [ -z "$PY" ]; then echo 'QA_PYTHON312_MISSING' >&2;exit 2;fi
export PYTHONDONTWRITEBYTECODE=1
"$PY" "$ROOT/deploy/manager.py" verify --package-only --bundle "$ROOT" >/dev/null
TMP="$(mktemp -d /tmp/xunjia-package-qa-XXXXXXXX)"
trap 'rm -rf -- "$TMP"' EXIT
"$PY" -m venv "$TMP/venv"
"$TMP/venv/bin/python" -m pip install --no-index --no-deps --disable-pip-version-check \
  --find-links="$ROOT/wheels/$(uname -m)" --find-links="$ROOT/wheels/common" \
  -r "$ROOT/requirements-dev.lock" > "$TMP/install.log" 2>&1
"$TMP/venv/bin/python" -m pip check
cd "$ROOT"
PYTHONPATH="$ROOT/app:$ROOT" "$TMP/venv/bin/python" -m pytest -q -p no:cacheprovider \
  --basetemp="$TMP/tests" tests/release tests/acceptance tests/cutover tests/negotiation --disable-warnings --tb=short
