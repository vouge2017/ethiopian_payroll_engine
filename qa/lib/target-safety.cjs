'use strict';

/**
 * Thin Node adapter around the single safety policy in scripts/target_safety.py.
 *
 * All validation rules and clean-environment construction live in the Python
 * policy. This module serializes policy requests, invokes the policy, and
 * enforces the resolved same-origin boundary on Playwright browser contexts.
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
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);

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

function serializeEnv(env) {
  const serializedEnv = {};
  for (const [key, value] of Object.entries(env)) {
    if (typeof value === 'string') serializedEnv[key] = value;
  }
  return serializedEnv;
}

function runPolicy(request, env) {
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
  return payload;
}

function resolveE2ETarget(env = process.env, options = {}) {
  const request = {
    action: 'resolve_e2e_target',
    env: serializeEnv(env),
    app_env_name: options.appEnvName || 'E2E_BASE_URL',
    require_http: options.requireHttp !== false,
  };
  const payload = runPolicy(request, env);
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

function resolveLauncherTarget(env = process.env) {
  const request = {
    action: 'resolve_launcher_target',
    env: serializeEnv(env),
  };
  const payload = runPolicy(request, env);
  return {
    baseURL: payload.baseURL,
    databaseUrl: payload.databaseUrl,
    leaseFile: payload.leaseFile,
  };
}

function isInertUrl(rawUrl) {
  return rawUrl === 'about:blank' || rawUrl.startsWith('data:') || rawUrl.startsWith('blob:');
}

async function installSameOriginGuard(context, baseUrl) {
  let baseOrigin;
  try {
    const parsedBase = new URL(baseUrl);
    if (parsedBase.username || parsedBase.password) {
      throw new Error('credentials are not allowed in the verified target');
    }
    baseOrigin = parsedBase.origin;
  } catch (error) {
    throw new TargetSafetyError(`Invalid verified target URL ${JSON.stringify(baseUrl)}: ${error.message}`);
  }

  const isAllowed = (candidate) => {
    if (isInertUrl(candidate)) return true;
    let parsed;
    try {
      parsed = new URL(candidate);
    } catch {
      return false;
    }
    if (parsed.username || parsed.password) return false;
    return parsed.origin === baseOrigin;
  };

  await context.route('**/*', async (route) => {
    const request = route.request();
    const url = request.url();
    if (isInertUrl(url)) {
      await route.continue();
      return;
    }
    if (!isAllowed(url)) {
      await route.abort();
      return;
    }
    try {
      const response = await route.fetch({ maxRedirects: 0 });
      if (REDIRECT_STATUSES.has(response.status())) {
        const headers = response.headers();
        const location = headers.location || headers.Location;
        if (!location) {
          await route.abort();
          return;
        }
        const destination = new URL(location, url).toString();
        if (!isAllowed(destination)) {
          await route.abort();
          return;
        }
      }
      await route.fulfill({ response });
    } catch {
      try {
        await route.abort();
      } catch {
        // The request may already be closed.
      }
    }
  });
}

module.exports = {
  TargetSafetyError,
  resolveE2ETarget,
  resolveLauncherTarget,
  installSameOriginGuard,
};
