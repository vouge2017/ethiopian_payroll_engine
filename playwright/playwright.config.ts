import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { defineConfig, devices } from '@playwright/test';
// @ts-ignore plain CommonJS adapter over the single Python safety policy
import targetSafety from '../qa/lib/target-safety.cjs';

// Validate synchronously before Playwright can start a browser or webServer.
// The adapter invokes scripts/target_safety.py; no policy is duplicated here.
const target = targetSafety.resolveE2ETarget(process.env, { appEnvName: 'BASE_URL' });

// Generate one lease path for the whole run. Playwright loads this config in
// the runner and again in each worker process; workers inherit the runner's
// environment, so reusing E2E_LAUNCHER_LEASE keeps every process bound to the
// launcher instance the runner starts instead of overwriting the lease.
const leasePath =
  process.env.E2E_LAUNCHER_LEASE ||
  path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'ep-e2e-launcher-')), 'lease.json');
process.env.BASE_URL = target.baseURL;
process.env.E2E_BASE_URL = target.baseURL;
process.env.E2E_DATABASE_URL = target.databaseUrl;
process.env.E2E_LAUNCHER_LEASE = leasePath;

function shellQuote(value: string): string {
  if (process.platform === 'win32') {
    return /[\s"]/.test(value) ? `"${value.replace(/"/g, '\\"')}"` : value;
  }
  return /[^A-Za-z0-9_./:@%+=,-]/.test(value) ? `'${value.replace(/'/g, "'\\''")}'` : value;
}

export default defineConfig({
  testDir: './tests',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 1,
  workers: process.env.CI ? 1 : undefined,
  reporter: 'html',

  use: {
    baseURL: target.baseURL,
    serviceWorkers: 'block',
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
  },

  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
    {
      name: 'firefox',
      use: { ...devices['Desktop Firefox'] },
    },
    {
      name: 'webkit',
      use: { ...devices['Desktop Safari'] },
    },
    {
      name: 'Mobile Chrome',
      use: { ...devices['Pixel 5'] },
    },
    {
      name: 'Mobile Safari',
      use: { ...devices['iPhone 12'] },
    },
  ],

  webServer: {
    command: `${shellQuote(target.python)} scripts/local_e2e_server.py --port ${target.port} --lease-file ${shellQuote(leasePath)}`,
    url: `${target.baseURL}/healthz`,
    cwd: target.repoRoot,
    env: target.serverEnv,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: 'pipe',
    stderr: 'pipe',
  },
});
