"""Execute Quick Start CSV parser/preview/import JavaScript in Node."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_TEST = REPO_ROOT / 'tests' / 'js' / 'quick_start_parser.test.mjs'


def test_quick_start_parser_js_executes_in_node():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for executable Quick Start parser tests')

    result = subprocess.run(
        [node, '--test', str(NODE_TEST)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )

    assert result.returncode == 0, (
        f'Node tests failed for {NODE_TEST}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}'
    )
    assert 'pass' in result.stdout.lower()
