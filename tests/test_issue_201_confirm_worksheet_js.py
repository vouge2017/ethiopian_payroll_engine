"""Execute the confirmation-page rejection-button JavaScript in Node."""

import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE_TEST = REPO_ROOT / 'tests' / 'js' / 'issue_201_confirm_worksheet.test.mjs'


def test_confirm_worksheet_js_executes_in_node():
    node = shutil.which('node')
    assert node is not None, 'Node.js is required for executable confirmation-page tests'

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
