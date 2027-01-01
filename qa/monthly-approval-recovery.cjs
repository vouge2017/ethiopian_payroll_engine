// Synthetic local browser journey; never target a hosted service.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const readline = require('node:readline');
const { chromium } = require('playwright-core');

const base = 'http://127.0.0.1:5099';
const evidence = process.env.PAYROLL_EVIDENCE_DIR;
if (!evidence || !process.env.TEST_DATABASE_URL?.startsWith('postgresql://synthetic@127.0.0.1:55434/ep_milestone_')) {
  throw new Error('Supply the explicitly named local disposable database and evidence directory.');
}
fs.mkdirSync(evidence, { recursive: true });
const server = spawn(process.env.PAYROLL_PYTHON, ['-u', 'qa/monthly_approval_fixture.py'], {
  env: process.env, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true,
});
let stderr = '';
server.stderr.on('data', chunk => { stderr += chunk; });

async function fixture() {
  const lines = readline.createInterface({ input: server.stdout });
  for await (const line of lines) {
    if (line.startsWith('FIXTURE ')) return JSON.parse(line.slice(8));
  }
  throw new Error(`Synthetic fixture exited: ${stderr}`);
}

async function main() {
  const { run_id: runId, cookie } = await fixture();
  const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    const context = await browser.newContext({ viewport: { width: 1365, height: 900 } });
    await context.addCookies([{ name: 'session', value: cookie, url: base }]);
    const page = await context.newPage();
    const confirmation = `${base}/payroll/${runId}/confirm`;
    const status = async () => (await page.request.get(`${base}/__synthetic/status`)).json();
    const control = async (fail, delay = 0) =>
      page.request.post(`${base}/__synthetic/control`, { data: { fail, delay } });
    const noNotApproved = async stage => {
      const text = (await page.locator('body').innerText()).toLowerCase();
      assert(!text.includes('not approved'), `${stage}: page declared "Not approved"`);
    };
    await page.goto(confirmation);
    await page.getByRole('heading', { name: 'Approve payroll' }).waitFor();
    assert.equal(await page.locator('#approve-form input[name=idempotency_key]').count(), 1);
    await page.screenshot({ path: `${evidence}/01-confirmation.png`, fullPage: true });

    // 1) Failed before commit: explicit JSON failure, no navigation, form usable.
    await control(true, 0);
    await page.evaluate(() => { window.__noReload = 'kept'; });
    await page.locator('#password').fill('Synthetic1!');
    await page.locator('#confirm_check').check();
    await page.locator('#approve-form button[type=submit]').click();
    await page.locator('#approval-outcome').waitFor({ state: 'visible' });
    await page.waitForFunction(() =>
      document.querySelector('#approval-outcome').innerText.includes('Approval did not complete.'));
    assert.equal(page.url(), confirmation);
    assert.equal(await page.evaluate(() => window.__noReload), 'kept');
    assert(await page.locator('#approve-form button[type=submit]').isEnabled());
    await noNotApproved('failed-before-commit');
    assert.deepEqual(await status(), { status: 'review', payslips: 0, keys: 0 });
    await page.screenshot({ path: `${evidence}/02-failed-before-commit.png`, fullPage: true });

    // 2) Slow successful commit on the same page without reload.
    await control(false, 3000);
    await page.locator('#approve-form button[type=submit]').click();
    await page.waitForFunction(() =>
      document.querySelector('#approval-outcome').innerText.includes('Submitting approval'));
    assert.equal(page.url(), confirmation);
    assert.equal(await page.evaluate(() => window.__noReload), 'kept');
    assert(!(await page.locator('#approve-form button[type=submit]').isEnabled()));
    await noNotApproved('slow-commit-pending');
    await page.screenshot({ path: `${evidence}/03-slow-commit-waiting.png`, fullPage: true });
    await page.waitForURL(`**/payroll/runs/${runId}`, { timeout: 15000 });
    assert.deepEqual(await status(), { status: 'completed', payslips: 1, keys: 1 });
    await page.screenshot({ path: `${evidence}/04-approved-results.png`, fullPage: true });

    // 3) Reopening confirmation for an approved run shows the no-JS page and
    // offers no second approval action.
    await page.goto(confirmation);
    assert((await page.locator('body').innerText()).includes('This run is already approved.'));
    assert.equal(await page.locator('#approve-form').count(), 0);
    assert.deepEqual(await status(), { status: 'completed', payslips: 1, keys: 1 });
    await page.screenshot({ path: `${evidence}/05-already-approved.png`, fullPage: true });
    console.log(JSON.stringify({
      precommitFailure: 'rolled back, explicit failure shown',
      slowCommit: 'waited without reload then navigated',
      approvedPage: 'already approved, no approval form',
      runId,
    }));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => server.kill());
