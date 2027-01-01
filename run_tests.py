#!/usr/bin/env python3
"""Run test files in separate processes to isolate module-level test state.

Child process exit codes determine success. Parsed pytest counts are only
reporting information; collection errors and unparseable failures must fail.

Usage:
    python3 run_tests.py              # run all, stop on first failure
    python3 run_tests.py --continue   # run all, report all failures
    python3 run_tests.py --verbose    # show each test name
    python3 run_tests.py --jobs 4     # run up to 4 test files at once

Each test file still runs in its own isolated child process. With ``--jobs``
above 1, files run in parallel and all files are run (like ``--continue``):
the first failure cannot cancel files already in flight, so every failure is
reported together at the end.
"""

import concurrent.futures
import glob
import os
import re
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
TEST_DIR = os.path.join(REPO_ROOT, 'tests')


def get_test_files():
    """Get all test_*.py files, sorted."""
    files = glob.glob(os.path.join(TEST_DIR, 'test_*.py'))
    return sorted(files)


def run_test_file(filepath, verbose=False):
    """Return (passed, failed, errors, skipped, output, child_exit_code)."""
    cmd = [sys.executable, '-m', 'pytest', filepath, '--tb=line', '-q']
    if verbose:
        cmd.append('-v')

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            cwd=REPO_ROOT,
        )
        output = result.stdout + result.stderr

        # Read summary lines only, including summaries with no passing tests.
        counts = {'passed': 0, 'failed': 0, 'errors': 0, 'skipped': 0}
        for line in output.splitlines():
            if not re.match(
                r'^\s*(?:=+\s*)?\d+ (?:passed|failed|errors?|skipped|warnings?|deselected|xfailed|xpassed)\b',
                line,
            ):
                continue
            for number, status in re.findall(r'(\d+) (passed|failed|errors?|skipped)\b', line):
                counts['errors' if status == 'error' else status] = int(number)
        passed, failed, errors, skipped = (counts[key] for key in ('passed', 'failed', 'errors', 'skipped'))

        return passed, failed, errors, skipped, output, result.returncode

    except subprocess.TimeoutExpired as exc:

        def diagnostic(value):
            return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else (value or '')

        output = diagnostic(exc.stdout) + diagnostic(exc.stderr)
        return 0, 0, 1, 0, output + '\nTIMEOUT after 120s', 2


def parse_jobs(argv):
    """Return the worker count from ``--jobs N`` / ``--jobs=N``; default 1."""
    jobs = 1
    for index, arg in enumerate(argv):
        if arg == '--jobs':
            if index + 1 >= len(argv):
                print('ERROR: --jobs needs a number', file=sys.stderr)
                sys.exit(2)
            value = argv[index + 1]
        elif arg.startswith('--jobs='):
            value = arg.split('=', 1)[1]
        else:
            continue
        try:
            jobs = int(value)
        except ValueError:
            print(f'ERROR: --jobs expects a whole number, got {value!r}', file=sys.stderr)
            sys.exit(2)
        if jobs < 1:
            print('ERROR: --jobs must be at least 1', file=sys.stderr)
            sys.exit(2)
    return jobs


def main():
    continue_on_failure = '--continue' in sys.argv
    verbose = '--verbose' in sys.argv
    jobs = parse_jobs(sys.argv[1:])

    test_files = get_test_files()
    if not test_files:
        print('ERROR: no test files selected', file=sys.stderr)
        sys.exit(5)
    if jobs == 1:
        print(f'Running {len(test_files)} test files in separate processes...\n')
    else:
        print(f'Running {len(test_files)} test files in separate processes, {jobs} at a time...\n')

    total_passed = 0
    total_failed = 0
    total_errors = 0
    total_skipped = 0
    failed_files = []
    start_time = time.time()

    def record(filename, result):
        nonlocal total_passed, total_failed, total_errors, total_skipped
        passed, failed, errors, skipped, output, returncode = result
        total_passed += passed
        total_failed += failed
        total_errors += errors
        total_skipped += skipped
        if returncode != 0:
            failed_files.append(filename)
        return passed, failed, errors, skipped, output, returncode

    if jobs == 1:
        for i, filepath in enumerate(test_files):
            filename = os.path.basename(filepath)
            sys.stdout.write(f'[{i + 1}/{len(test_files)}] {filename:45s} ')
            sys.stdout.flush()

            passed, failed, errors, skipped, output, returncode = record(filename, run_test_file(filepath, verbose))

            if returncode == 0:
                print(f'✅ {passed} passed' + (f', {skipped} skipped' if skipped else ''))
            else:
                print(f'❌ {passed} passed, {failed} failed, {errors} errors')
                # Ordinary CI runs need the failed child's reason, not only counts.
                print(output.rstrip() or f'Child exited with code {returncode} without output.')
                if not continue_on_failure:
                    print('\nStopping on first failure. Use --continue to run all.')
                    break
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            pending = {pool.submit(run_test_file, filepath, verbose): filepath for filepath in test_files}
            for completed, future in enumerate(concurrent.futures.as_completed(pending), start=1):
                filepath = pending[future]
                filename = os.path.basename(filepath)
                passed, failed, errors, skipped, output, returncode = record(filename, future.result())
                if returncode == 0:
                    print(
                        f'[{completed}/{len(test_files)}] {filename:45s} ✅ {passed} passed'
                        + (f', {skipped} skipped' if skipped else ''),
                        flush=True,
                    )
                else:
                    print(
                        f'[{completed}/{len(test_files)}] {filename:45s} ❌ {passed} passed, {failed} failed, {errors} errors',
                        flush=True,
                    )
                    print(output.rstrip() or f'Child exited with code {returncode} without output.', flush=True)

    failed_files.sort()
    elapsed = time.time() - start_time
    print(f'\n{"=" * 60}')
    print(f'TOTAL: {total_passed} passed, {total_failed} failed, {total_errors} errors, {total_skipped} skipped')
    print(f'TIME: {elapsed:.1f}s')
    if failed_files:
        print(f'FAILED FILES: {", ".join(failed_files)}')
    print(f'{"=" * 60}')

    sys.exit(1 if failed_files else 0)


if __name__ == '__main__':
    main()
