'use strict';

/**
 * Thin Node adapter around the single safety policy in scripts/target_safety.py.
 *
 * All validation rules and clean-environment construction live in the Python
 * policy. This module only serializes the request, invokes the policy, and
 * turns policy refusals into exceptions for Playwright configuration.
 */

const path = require('node:path');
const { spawnSync } = require('node:child_process');

const REPO_ROOT = path.resolve(__dirname, '..', '..');
const POLICY_SCRIPT = path.join(REPO_ROOT, 'scripts', 'target_safety.py');
const OS_ENV_KEYS = [
  'PATH',
  'Path',
  'SYSTEMROOT',
  'SystemRoot',
  'SYSTEMDRIVE',
  'SystemDrive',
  'WINDIR',
  'windir',
  'COMSPEC',
  'ComSpec',
  'PATHEXT',
  'Pathext',
  'TEMP',
  'TMP',
  'TMPDIR',
  'HOME',
  'USERPROFILE',
  'APPDATA',
  'LOCALAPPDATA',
  'ProgramFiles',
  'ProgramFiles(x86)',
  'ProgramData',
  'NUMBER_OF_PROCESSORS',
  'PROCESSOR_ARCHITECTURE',
  'OS',
  'LANG',
  'LC_ALL',
];

class TargetSafetyError extends Error {
  constructor(message) {
    super(message);
    this.name = 'TargetSafetyError';
  }
}

function pythonCommand(env) {
  for (const key of ['PAYROLL_PYTHON', 'PYTHON']) {
    const value = env[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function resolveE2ETarget(env = process.env, options = {}) {
  const serializedEnv = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value === 'string') serializedEnv[key] = value;
  }
  const request = {
    action: 'resolve_e2e_target',
    env: serializedEnv,
    app_env_name: options.appEnvName || 'E2E_BASE_URL',
    require_http: options.requireHttp !== false,
  };
  const childEnv = {};
  for (const key of OS_ENV_KEYS) {
    if (typeof env[key] === 'string') childEnv[key] = env[key];
  }
  childEnv.PYTHONIOENCODING = 'utf-8';
  childEnv.PYTHONUTF8 = '1';

  const result = spawnSync(pythonCommand(env), [POLICY_SCRIPT, '--json-request'], {
    cwd: REPO_ROOT,
    env: childEnv,
    input: JSON.stringify(request),
    encoding: 'utf8',
    timeout: 60000,
    maxBuffer: 2 * 1024 * 1024,
  });
  if (result.error) {
    throw new TargetSafetyError(
      `Could not run target safety policy with ${JSON.stringify(pythonCommand(env))}: ${result.error.message}`,
    );
  }
  const lines = String(result.stdout || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  let payload = null;
  if (lines.length > 0) {
    try {
      payload = JSON.parse(lines[lines.length - 1]);
    } catch {
      payload = null;
    }
  }
  if (result.status !== 0 || !payload || payload.ok !== true) {
    const detail =
      payload && typeof payload.message === 'string' && payload.message
        ? payload.message
        : String(result.stderr || result.stdout || '').trim() ||
          `Target safety policy exited with status ${result.status}`;
    throw new TargetSafetyError(detail);
  }
  return {
    baseURL: payload.baseURL,
    databaseUrl: payload.databaseUrl,
    protocol: payload.protocol,
    port: payload.port,
    python: payload.python,
    repoRoot: payload.repoRoot,
    serverEnv: payload.serverEnv,
  };
}

module.exports = {
  TargetSafetyError,
  resolveE2ETarget,
};
