"""DPR06 exercises the actual Vue SFC and HTTP normalizer."""
from pathlib import Path
import subprocess


def test_dpr06_actual_quote_component_dynamic_bidirectional_mode():
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(['node', 'web/tests/developer/run.mjs',
                             'tests/acceptance/dpr_frontend_20261102.test.ts',
                             'tests/acceptance/dpr_frontend_revision_20261103.test.ts'],
                            cwd=root, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'pass 8' in result.stdout, result.stdout
