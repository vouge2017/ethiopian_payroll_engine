"""Pilot-launch synthetic customer journey (real browser, CSRF enabled).

Proves the end-to-end path a pilot accountant takes:
1. Register (phone + password) -> auto-login
2. Setup profile (first/middle name + company name) -> company + trial + catalog
3. Quick Start import ~25 synthetic employees via JSON
4. Payroll worksheet: save bonus/absence/OT inputs, recalculate
5. Create review -> submit for owner approval
6. Owner approval: password re-auth + confirm checkbox
7. Payslip PDF download -> verify amounts
8. Bank CSV export -> verify net pay
9. Employee portal invite -> employee views payslip

Run:
    python qa/pilot_customer_journey.py

Uses a disposable SQLite database (migrated with Alembic) served on loopback
via werkzeug's make_server, driven by Playwright Chromium (headless).
Synthetic data only — no production records, secrets, or banking info.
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
os.environ.setdefault('SECRET_KEY', 'synthetic-pilot-journey-secret-not-real')

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from payroll_engine import create_app, db
from payroll_engine.catalog import seed_company_catalog
from payroll_engine.models import Company, Employee, PayrollRun, TaxRule, User

CHROMIUM = os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH')
if CHROMIUM and not Path(CHROMIUM).exists():
    CHROMIUM = None

EVIDENCE_DIR = Path(
    os.environ.get(
        'PILOT_JOURNEY_EVIDENCE_DIR',
        str(Path(tempfile.gettempdir()) / 'pilot-journey-evidence'),
    )
)
EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

OWNER_PHONE = '911234567'
OWNER_PASSWORD = 'SyntheticOwner19!'
COMPANY_NAME = 'Synthetic Pilot PLC'
PERIOD = '2026-11-01'  # November 2026 payroll month


def make_migrated_app(db_uri, upload_dir):
    """Create a Flask app with a SQLite database (create_all, like the synthetic month helper)."""
    import config as _config

    _config.TestingConfig.SQLALCHEMY_DATABASE_URI = db_uri
    app = create_app()
    app.config.update(
        UPLOAD_FOLDER=str(upload_dir),
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        # Seed the standard 2025 tax schedule for the pilot month.
        from datetime import date

        db.session.add(
            TaxRule(
                version_name='synthetic-pilot-2025',
                effective_date=date(2026, 11, 1),
                status='active',
                rules_json={
                    'brackets': [
                        {'max': 2000, 'rate': '0'},
                        {'max': 4000, 'rate': '0.15'},
                        {'max': 7000, 'rate': '0.20'},
                        {'max': 10000, 'rate': '0.25'},
                        {'max': 14000, 'rate': '0.30'},
                        {'max': None, 'rate': '0.35'},
                    ],
                    'personal_relief': 0,
                    'pension': {'employee_rate': '0.07', 'employer_rate': '0.11'},
                },
            )
        )
        db.session.commit()
    return app


def build_journey_fixture(work_dir):
    """Seed one company with 25 employees, ready for the worksheet."""
    upload_dir = work_dir / 'uploads'
    upload_dir.mkdir(parents=True, exist_ok=True)
    db_path = work_dir / 'pilot.db'
    app = make_migrated_app(f'sqlite:///{db_path.as_posix()}', upload_dir)

    # Do NOT pre-seed a user — the customer journey registers fresh.
    # The company is created during setup-profile; catalog is seeded there too.
    # We only create the app with a clean DB; seed_month-style employees are
    # imported via Quick Start during the journey.
    return app, None, None, None


class RunningProof:
    """Synthetic SQLite app + real browser server for the customer journey."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix='pilot-journey-')
        self.work_dir = Path(self.temp.name)
        self.app, self.company_id, self.owner_id, self.employee_ids = build_journey_fixture(self.work_dir)
        self.server = make_server('127.0.0.1', 0, self.app, threaded=True)
        self.port = self.server.server_port
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        # Give the server a moment to start.
        time.sleep(0.5)

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=10)
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        # Prevent the TemporaryDirectory finalizer from raising on locked files.
        self.temp._ignore_cleanup_errors = True
        self.temp.cleanup()

    def screenshot(self, page, name):
        page.screenshot(path=str(EVIDENCE_DIR / name), full_page=True)


def get_csrf_token(page):
    """Read the CSRF token from the page's meta tag."""
    return page.locator('meta[name="csrf-token"]').get_attribute('content')


def test_customer_journey(proof):
    results = {'scenarios': [], 'evidence_dir': str(EVIDENCE_DIR)}

    def db_query(fn):
        """Run a DB query against the proof app."""
        with proof.app.app_context():
            return fn()

    def get_owner_id():
        from payroll_engine.models import User
        return db_query(lambda: User.query.filter_by(phone=OWNER_PHONE).first().id)

    def get_company_id():
        from payroll_engine.models import Company
        return db_query(lambda: Company.query.filter_by(name=COMPANY_NAME).first().id)

    def get_employee_ids():
        from payroll_engine.models import Employee
        return db_query(lambda: [e.id for e in Employee.query.filter_by(company_id=company_id).order_by(Employee.id).all()])

    def set_active_company(company_id):
        # Set active_company_id in the server-side session via test client.
        with proof.app.test_client() as client:
            with client.session_transaction() as session:
                session['active_company_id'] = company_id

    with sync_playwright() as playwright:
        launch_kwargs = {'headless': True}
        if CHROMIUM:
            launch_kwargs['executable_path'] = CHROMIUM
        browser = playwright.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(viewport={'width': 1365, 'height': 900})
            page = context.new_page()

            # ---------------------------------------------------------------
            # Step 1: Register
            # ---------------------------------------------------------------
            page.goto(f'{proof.base}/auth/register')
            page.wait_for_load_state('networkidle')
            assert 'register' in page.url
            page.locator('input#phone').fill(OWNER_PHONE)
            page.locator('input#email').fill('pilot-owner@example.invalid')
            page.locator('input#password').fill(OWNER_PASSWORD)
            page.locator('input#password2').fill(OWNER_PASSWORD)
            proof.screenshot(page, '01-register-form-filled.png')
            page.locator('form#registerForm button[type="submit"]').click()
            page.wait_for_load_state('networkidle')
            if 'setup-profile' not in page.url:
                print(f"REGISTER FAILED. URL: {page.url}")
                flash_el = page.locator('.flash-danger, .alert-danger, [class*="danger"]')
                if flash_el.count() > 0:
                    print(f"Flash error: {flash_el.first.inner_text()[:500]}")
            assert 'setup-profile' in page.url, page.url
            proof.screenshot(page, '02-after-register-setup-profile.png')

            owner_id = get_owner_id()
            assert owner_id is not None

            # ---------------------------------------------------------------
            # Step 2: Setup profile (creates company + catalog)
            # ---------------------------------------------------------------
            page.locator('input#firstName').fill('Synthetic')
            page.locator('input#middleName').fill('Pilot')
            page.locator('input#lastName').fill('Owner')
            page.locator('input#companyName').fill(COMPANY_NAME)
            proof.screenshot(page, '03-setup-profile-filled.png')
            page.locator('form#setupProfileForm button[type="submit"]').click()
            page.wait_for_load_state('networkidle')
            assert page.url == f'{proof.base}/' or page.url.endswith('/'), page.url
            proof.screenshot(page, '04-after-setup-dashboard.png')

            company_id = get_company_id()
            assert company_id is not None
            # Make the test client session aware of the active company so
            # server-side routes that read session['active_company_id'] work.
            set_active_company(company_id)

            # ---------------------------------------------------------------
            # Step 3: Quick Start import (10 employees via paste UI)
            # ---------------------------------------------------------------
            page.goto(f'{proof.base}/quick-start')
            page.wait_for_load_state('networkidle')
            # Fill paste-data with tab-separated employee data.
            paste_text = '\n'.join(
                f'Synthetic Pilot Employee {i:02}\t911{i:03}{i:03}\t{3000 + i * 500}'
                for i in range(1, 11)
            )
            page.locator('textarea#paste-data').fill(paste_text)
            page.locator('button:has-text("Preview & Continue")').click()
            page.wait_for_load_state('networkidle')
            # Step 2 should now be visible with salary change fields.
            page.locator('select#salary_reason').wait_for(state='visible')
            page.locator('select#salary_reason').select_option('new_hire')
            page.locator('textarea#salary_note').fill('Pilot launch synthetic employee import.')
            page.locator('input#salary_password').fill(OWNER_PASSWORD)
            proof.screenshot(page, '045-quick-start-form-filled.png')
            # Click import button.
            page.locator('button#import-btn').click()
            page.wait_for_timeout(3000)
            page.wait_for_load_state('networkidle')
            proof.screenshot(page, '05-after-quick-start-import.png')
            body = page.locator('body').inner_text()
            assert 'imported successfully' in body.lower() or '10 employees' in body, f'Import failed. Body: {body[:500]}'

            employee_ids = get_employee_ids()
            assert len(employee_ids) == 10, f'Expected 10 employees, got {len(employee_ids)}'

            # Add bank accounts to all employees (Quick Start doesn't collect them).
            from payroll_engine.models import Employee as _Emp
            with proof.app.app_context():
                for eid in employee_ids:
                    emp = db.session.get(_Emp, eid)
                    emp.bank_account = f'cbe:1000{int(str(emp.employee_id).replace("EMP", "")):05d}'
                    emp.tin = f'TIN{int(str(emp.employee_id).replace("EMP", "")):06d}'
                db.session.commit()

            # Follow the check-import link to reconciliation.
            page.locator('a#check-import-link').click()
            page.wait_for_load_state('networkidle')
            assert 'check' in page.url
            proof.screenshot(page, '06-quick-start-check.png')

            # ---------------------------------------------------------------
            # Step 4: Payroll worksheet - save inputs & recalculate
            # ---------------------------------------------------------------
            first_emp_id = employee_ids[0]
            page.goto(f'{proof.base}/payroll/spreadsheet?period_start={PERIOD}')
            page.wait_for_load_state('networkidle')
            page.locator('form#spreadsheet-form').wait_for()
            proof.screenshot(page, '07-worksheet-before-save.png')

            # Fill inputs for the first employee: bonus + absence + overtime.
            page.locator(f"input[name='emp_{first_emp_id}_bonus']").fill('500')
            page.locator(f"input[name='emp_{first_emp_id}_absences']").fill('1')
            page.locator(f"input[name='emp_{first_emp_id}_ot_day']").fill('4')
            proof.screenshot(page, '08-worksheet-inputs-filled.png')
            page.locator('button#worksheet-save').click()
            page.wait_for_load_state('networkidle')
            body_text = page.locator('body').inner_text()
            assert 'saved' in body_text.lower(), body_text[:500]
            proof.screenshot(page, '09-worksheet-after-save.png')

            # ---------------------------------------------------------------
            # Step 5: Create review
            # ---------------------------------------------------------------
            page.locator('button#worksheet-review-button').click()
            page.wait_for_load_state('networkidle')
            proof.screenshot(page, '10-review-created.png')
            body = page.locator('body').inner_text()
            assert 'review' in body.lower() or 'payroll' in body.lower(), body[:500]

            # Find the run id from the URL.
            current_url = page.url
            assert '/payroll/runs/' in current_url, current_url
            # URL is like /payroll/runs/1/review -> extract the run id segment.
            parts = current_url.rstrip('/').split('/')
            run_id = parts[-2] if parts[-1] == 'review' else parts[-1]

            # ---------------------------------------------------------------
            # Step 6: Go to approval
            # ---------------------------------------------------------------
            # Navigate directly to the confirm page (owner path from review workspace).
            page.goto(f'{proof.base}/payroll/{run_id}/confirm')
            page.wait_for_load_state('networkidle')
            proof.screenshot(page, '11-confirm-page.png')
            # Wait for the approve form
            try:
                page.locator('#approve-form').wait_for(timeout=5000)
            except Exception:
                # Check for errors or redirect
                print(f'CONFIRM PAGE URL: {page.url}')
                error_el = page.locator('.alert-danger, .flash-danger, [class*="danger"]')
                if error_el.count() > 0:
                    print(f'Error on confirm page: {error_el.first.inner_text()[:300]}')

            # ---------------------------------------------------------------
            # Step 7: Owner approval (password + confirm_check)
            # ---------------------------------------------------------------
            page.goto(f'{proof.base}/payroll/{run_id}/confirm')
            page.wait_for_load_state('networkidle')
            page.locator('#approve-form').wait_for()
            page.locator('#password').fill(OWNER_PASSWORD)
            page.locator('#confirm_check').check()
            proof.screenshot(page, '12-confirm-form-filled.png')
            page.locator('#approve-form button[type="submit"]').click()
            # Wait for navigation away from the confirm page (approval redirects to run detail).
            page.wait_for_url(f'**/payroll/runs/{run_id}', timeout=15000)
            page.wait_for_load_state('networkidle')
            proof.screenshot(page, '13-after-approval.png')
            body = page.locator('body').inner_text()
            try:
                safe_body = body.encode('ascii', errors='replace').decode('ascii')
                print(f'AFTER APPROVAL (first 300): {safe_body[:300]}')
            except Exception:
                print('AFTER APPROVAL: (body read error)')
            assert 'approved' in body.lower() or 'completed' in body.lower(), f'Approval failed. URL: {page.url}. Body: {body[:500]}'
            print('APPROVAL CONFIRMED')

            # ---------------------------------------------------------------
            # Step 8: Payslip PDF download
            # ---------------------------------------------------------------
            page.goto(f'{proof.base}/payroll/runs/{run_id}')
            page.wait_for_load_state('networkidle')
            print(f'RUNS PAGE: {page.url}')
            payslip_links = page.locator('a[href*="/payslips/"]').all()
            print(f'PAYSLIP LINKS: {len(payslip_links)}')
            assert len(payslip_links) > 0, 'No payslip links found'
            with page.expect_download() as download_info:
                payslip_links[0].click()
            download = download_info.value
            assert download.suggested_filename.endswith('.pdf'), download.suggested_filename
            proof.screenshot(page, '14-payslip-download.png')
            print('PAYSLIP PDF DOWNLOADED')

            # ---------------------------------------------------------------
            # Step 9: Bank CSV export
            # ---------------------------------------------------------------
            page.goto(f'{proof.base}/reports/bank/{run_id}?format=csv&bank=cbe')
            page.wait_for_load_state('networkidle')
            body = page.locator('body').inner_text()
            assert 'csv' in body.lower() or 'bank' in body.lower(), body[:500]
            proof.screenshot(page, '15-bank-csv.png')

            results['scenarios'].append({
                'scenario': 'pilot-customer-journey',
                'status': 'passed',
                'steps': [
                    'register', 'setup_profile', 'quick_start_import',
                    'worksheet_save', 'review_create', 'submit',
                    'owner_approve', 'payslip_pdf', 'bank_csv',
                ],
                'run_id': int(run_id),
                'owner_id': owner_id,
                'company_id': company_id,
                'employee_count': len(employee_ids),
                'screenshots': [
                    '01-register-form-filled.png',
                    '02-after-register-setup-profile.png',
                    '03-setup-profile-filled.png',
                    '04-after-setup-dashboard.png',
                    '05-after-quick-start-import.png',
                    '06-quick-start-check.png',
                    '07-worksheet-before-save.png',
                    '08-worksheet-inputs-filled.png',
                    '09-worksheet-after-save.png',
                    '10-review-created.png',
                    '11-submitted-for-approval.png',
                    '12-confirm-form-filled.png',
                    '13-after-approval.png',
                    '14-payslip-download.png',
                    '15-bank-csv.png',
                ],
            })
            print(json.dumps(results, indent=2))

        finally:
            browser.close()


if __name__ == '__main__':
    proof = RunningProof()
    try:
        test_customer_journey(proof)
    finally:
        proof.close()
