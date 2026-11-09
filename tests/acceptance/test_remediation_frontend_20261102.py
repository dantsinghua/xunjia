"""Run actual Vue SFC regression cases through the existing project compiler."""
from pathlib import Path
import subprocess
import sys


def test_actual_quote_components_remediation():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ['node', 'web/tests/developer/run.mjs',
         'tests/acceptance/remediation_frontend_20261102.test.ts'],
        cwd=root, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'pass 11' in result.stdout, result.stdout


def test_real_browser_remediation_in_its_own_event_loop():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q',
         'tests/acceptance/remediation_browser_20261102.py'],
        cwd=root, text=True, capture_output=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '3 passed' in result.stdout, result.stdout


def test_retired_row_store_has_no_remaining_production_imports():
    root = Path(__file__).resolve().parents[2]
    assert not (root/'web/src/lib/rowStore.ts').exists()
    references = [str(path.relative_to(root)) for path in (root/'web/src').rglob('*')
                  if path.is_file() and path.suffix in ('.ts','.vue','.js')
                  and 'rowStore' in path.read_text()]
    assert references == []
