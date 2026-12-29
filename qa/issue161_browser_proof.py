"""Issue #161 local browser proof (synthetic SQLite data + Playwright Chromium).

Proves in a real browser without assuming a page reload:
1. A failed-before-commit approval returns an explicit JSON failure and the UI
   says approval did not complete, re-enabling the form; nothing was committed.
2. A slow successful commit leaves the page in a busy/waiting state, never
   claims failure, and navigates to the approved run after confirmation.
3. A lost approval response (network failure after the server committed) shows
   pending/waiting text, keeps the button disabled, polls the status endpoint,
   and reaches the approved run without ever saying "Not approved".

Run:
    python qa/issue161_browser_proof.py
"""

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('DB_ENCRYPTION_KEY', '00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff')
os.environ.setdefault('SECRET_KEY', 'synthetic-browser-proof-secret-not-real')

from helpers_synthetic_month import (
    PASSWORD,
    PERIOD,
    MonthDate,
    make_app,
    seed_month,
)
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

import payroll_engine.services.payroll_service as payroll_service
import payroll_engine.tasks as tasks
from payroll_engine import db
from payroll_engine.models import ApprovalIdempotency, PayrollRun, Payslip

CHROMIUM = os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH')
if CHROMIUM and not Path(CHROMIUM).exists():
    CHROMIUM = None
EVIDENCE_DIR = Path(
    os.environ.get(
        'ISSUE161_EVIDENCE_DIR',
        str(Path(tempfile.gettempdir()) / 'issue161-browser-evidence'),
    )
)
EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)


def build_review_fixture(work_dir):
    """Create a synthetic month run ready for owner approval at confirm."""
    upload_dir = work_dir / 'uploads'
    upload_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / 'proof.db'
    app = make_app(f'sqlite:///{db_path.as_posix()}', upload_dir)
    app.config['TESTING'] = True

    company_id, user_id, employees = seed_month(app)
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    data = {'period_start': PERIOD.isoformat(), 'action': 'calculate', 'emp_id': [str(e) for e in employees]}
    for index, employee_id in enumerate(employees, 1):
        for key in ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest', 'absences', 'advance', 'bonus'):
            data[f'emp_{employee_id}_{key}'] = '0'
        if index == 6:
            data[f'emp_{employee_id}_absences'] = '2'
        if index == 9:
            data[f'emp_{employee_id}_ot_day'] = '4'

    with (
        patch('payroll_engine.services.worksheet.date', MonthDate),
        patch('payroll_engine.payroll_bp.date', MonthDate),
    ):
        response = client.post('/payroll/spreadsheet', data=data)
        assert response.status_code == 302, response.get_data(as_text=True)
        response = client.post('/payroll/spreadsheet/review', data={'period_start': PERIOD.isoformat()})
        assert response.status_code == 302, response.get_data(as_text=True)
        with app.app_context():
            run = PayrollRun.query.filter_by(company_id=company_id, source='spreadsheet').one()
            run_id = run.id
            assert run.status == 'review'
        response = client.post(f'/payroll/runs/{run_id}/submit')
        assert response.status_code == 302
        with app.app_context():
            assert db.session.get(PayrollRun, run_id).status == 'pending_approval'

    with app.app_context():
        from payroll_engine.models import User

        owner = db.session.get(User, user_id)
        owner_email = owner.email

    return app, company_id, run_id, owner_email


class RunningProof:
    """Synthetic SQLite app + controllable approval failure/delay."""

    def __init__(self, label):
        self.label = label
        self.temp = tempfile.TemporaryDirectory(prefix=f'issue161-{label}-')
        self.work_dir = Path(self.temp.name)
        self.app, self.company_id, self.run_id, self.owner_email = build_review_fixture(self.work_dir)
        self.state = {'fail': False, 'delay': 0.0}
        self._original_audit = payroll_service.create_audit_log
        state = self.state
        original = self._original_audit

        def controlled_audit(*args, **kwargs):
            action = args[2] if len(args) > 2 else kwargs.get('action')
            if action == 'payroll_run_completed':
                if state['fail']:
                    raise RuntimeError('synthetic pre-commit failure')
                if state['delay']:
                    time.sleep(state['delay'])
            return original(*args, **kwargs)

        self._audit_patch = patch.object(payroll_service, 'create_audit_log', controlled_audit)
        self._queue_patch = patch.object(tasks, '_get_queue', lambda: None)
        self._audit_patch.start()
        self._queue_patch.start()
        self.server = make_server('127.0.0.1', 0, self.app, threaded=True)
        self.port = self.server.server_port
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=10)
        self._queue_patch.stop()
        self._audit_patch.stop()
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp.cleanup()

    def db_state(self):
        with self.app.app_context():
            run = db.session.get(PayrollRun, self.run_id)
            return {
                'status': run.status,
                'pdf_pending': bool(run.pdf_pending),
                'pdf_batch_id': run.pdf_batch_id,
                'payslips': Payslip.query.filter_by(company_id=self.company_id, payroll_run_id=self.run_id).count(),
                'idempotency_keys': ApprovalIdempotency.query.filter_by(
                    company_id=self.company_id, payroll_run_id=self.run_id
                ).count(),
            }


def body_text(page):
    return page.locator('body').inner_text()


def assert_no_not_approved(page, stage):
    text = body_text(page).lower()
    assert 'not approved' not in text, f'{stage}: UI declared "Not approved":\n{text[:2000]}'


def login_and_open_confirm(browser, proof):
    context = browser.new_context(viewport={'width': 1365, 'height': 900})
    page = context.new_page()
    page.goto(f'{proof.base}/auth/login')
    page.locator('input[name="login_id"]').fill(proof.owner_email)
    page.locator('input[name="password"]').fill(PASSWORD)
    page.locator('button[type="submit"]').click()
    page.wait_for_load_state('networkidle')
    page.goto(f'{proof.base}/payroll/{proof.run_id}/confirm')
    page.get_by_role('heading', name='Approve payroll').wait_for()
    assert page.locator('#approve-form').count() == 1
    return context, page


def scenario_failed_then_slow_success(browser):
    proof = RunningProof('failed-slow')
    screenshots = []
    try:
        context, page = login_and_open_confirm(browser, proof)
        try:
            page.evaluate("window.__issue161NoReload = 'kept'")
            page.locator('#password').fill(PASSWORD)
            page.locator('#confirm_check').check()
            page.screenshot(path=str(EVIDENCE_DIR / '01-confirm-before-submit.png'), full_page=True)
            screenshots.append('01-confirm-before-submit.png')

            # 1) Known pre-commit failure: explicit JSON failure, form re-enabled.
            proof.state['fail'] = True
            page.locator('#approve-form button[type="submit"]').click()
            page.locator('#approval-outcome').wait_for(state='visible')
            page.wait_for_function(
                "document.querySelector('#approval-outcome').innerText.includes('Approval did not complete.')"
            )
            assert page.url.endswith(f'/payroll/{proof.run_id}/confirm')
            assert page.evaluate('window.__issue161NoReload') == 'kept'
            assert_no_not_approved(page, 'failed-before-commit')
            assert page.locator('#approve-form button[type="submit"]').is_enabled()
            state = proof.db_state()
            assert state['status'] == 'pending_approval', state
            assert state['payslips'] == 0, state
            assert state['idempotency_keys'] == 0, state
            page.screenshot(path=str(EVIDENCE_DIR / '02-failed-before-commit.png'), full_page=True)
            screenshots.append('02-failed-before-commit.png')

            # 2) Slow successful commit on the same page (no reload) with the
            # same idempotency key; the UI waits and then navigates to results.
            proof.state['fail'] = False
            proof.state['delay'] = 3.0
            page.locator('#approve-form button[type="submit"]').click()
            page.wait_for_function(
                "document.querySelector('#approval-outcome').innerText.includes('Submitting approval')",
                timeout=2000,
            )
            assert page.evaluate('window.__issue161NoReload') == 'kept'
            assert page.url.endswith(f'/payroll/{proof.run_id}/confirm')
            assert not page.locator('#approve-form button[type="submit"]').is_enabled()
            assert_no_not_approved(page, 'slow-commit-pending')
            page.screenshot(path=str(EVIDENCE_DIR / '03-slow-commit-waiting.png'), full_page=True)
            screenshots.append('03-slow-commit-waiting.png')
            page.wait_for_url(f'**/payroll/runs/{proof.run_id}', timeout=15000)
            state = proof.db_state()
            assert state['status'] == 'completed', state
            assert state['payslips'] == 10, state
            assert state['idempotency_keys'] == 1, state
            page.screenshot(path=str(EVIDENCE_DIR / '04-slow-commit-approved.png'), full_page=True)
            screenshots.append('04-slow-commit-approved.png')
            return {
                'scenario': 'failed-before-commit-then-slow-success',
                'failed_before_commit': 'explicit failure, nothing committed, form re-enabled',
                'slow_success': 'waited without reload then navigated to approved run',
                'final_db': state,
                'screenshots': screenshots,
            }
        finally:
            context.close()
    finally:
        proof.close()


def scenario_lost_response_polls_to_confirmed(browser):
    proof = RunningProof('lost-response')
    screenshots = []
    try:
        context, page = login_and_open_confirm(browser, proof)
        try:
            page.evaluate("window.__issue161NoReload = 'kept'")
            page.locator('#password').fill(PASSWORD)
            page.locator('#confirm_check').check()

            status_calls = {'count': 0}

            def intercept_approve(route):
                response = route.fetch()
                assert response.status == 200, response.status
                payload = response.json()
                assert payload['ok'] is True and payload['outcome'] == 'approved', payload
                # The server committed; drop the response before the browser sees it.
                route.abort('failed')

            def intercept_status(route):
                status_calls['count'] += 1
                if status_calls['count'] <= 2:
                    route.fulfill(
                        status=200,
                        content_type='application/json',
                        body=json.dumps({'status': 'pending_approval', 'approved_at': None}),
                    )
                else:
                    route.continue_()

            page.route('**/payroll/approve', intercept_approve)
            page.route(f'**/payroll/{proof.run_id}/status', intercept_status)
            page.locator('#approve-form button[type="submit"]').click()
            page.wait_for_function(
                "document.querySelector('#approval-outcome').innerText.includes('Waiting for confirmation')",
                timeout=5000,
            )
            assert page.url.endswith(f'/payroll/{proof.run_id}/confirm')
            assert page.evaluate('window.__issue161NoReload') == 'kept'
            assert not page.locator('#approve-form button[type="submit"]').is_enabled()
            assert_no_not_approved(page, 'lost-response-pending')
            assert status_calls['count'] >= 1
            page.screenshot(path=str(EVIDENCE_DIR / '05-lost-response-pending.png'), full_page=True)
            screenshots.append('05-lost-response-pending.png')

            # Wait for a second poll while the endpoint still reports pending;
            # the UI must keep saying waiting, never declare failure.
            deadline = time.time() + 8
            while status_calls['count'] < 2 and time.time() < deadline:
                page.wait_for_timeout(100)
            assert status_calls['count'] >= 2, status_calls
            assert page.url.endswith(f'/payroll/{proof.run_id}/confirm')
            assert page.evaluate('window.__issue161NoReload') == 'kept'
            assert 'Waiting for confirmation' in body_text(page)
            assert_no_not_approved(page, 'lost-response-second-poll')

            # Next poll sees the committed completed run and recovers.
            page.wait_for_url(f'**/payroll/runs/{proof.run_id}', timeout=15000)
            state = proof.db_state()
            assert state['status'] == 'completed', state
            assert state['payslips'] == 10, state
            assert state['idempotency_keys'] == 1, state
            assert status_calls['count'] >= 3, status_calls
            page.screenshot(path=str(EVIDENCE_DIR / '06-lost-response-recovered.png'), full_page=True)
            screenshots.append('06-lost-response-recovered.png')
            return {
                'scenario': 'lost-response-polls-to-confirmed',
                'pending_text': 'Waiting for confirmation / Do not submit again',
                'status_polls_before_confirmation': status_calls['count'],
                'never_said_not_approved': True,
                'final_db': state,
                'screenshots': screenshots,
            }
        finally:
            context.close()
    finally:
        proof.close()


def main():
    results = []
    with sync_playwright() as playwright:
        launch_kwargs = {'headless': True}
        if CHROMIUM:
            launch_kwargs['executable_path'] = CHROMIUM
        browser = playwright.chromium.launch(**launch_kwargs)
        try:
            results.append(scenario_failed_then_slow_success(browser))
            results.append(scenario_lost_response_polls_to_confirmed(browser))
        finally:
            browser.close()
    summary = {'status': 'passed', 'evidence_dir': str(EVIDENCE_DIR), 'scenarios': results}
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
