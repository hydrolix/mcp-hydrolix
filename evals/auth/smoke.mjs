// No SDK, inference, MCP calls, credential files, or automatic retries.
// Importing this module performs no work; live execution requires --live.
import { pathToFileURL } from 'node:url';

export const expected = Object.freeze({
  repository: 'hydrolix/mcp-hydrolix',
  refs: Object.freeze(['refs/heads/main', 'refs/heads/emanb29/claude-federation-smoke']),
  workflow: 'hydrolix/mcp-hydrolix/.github/workflows/eval-auth-smoke.yml',
  audience: 'https://api.anthropic.com',
});

class SmokeError extends Error {
  constructor(code, status) { super(code); this.code = code; this.status = status; }
}
const fail = (code) => { throw new SmokeError(code); };
const present = (env, key) => Object.hasOwn(env, key);

export function checkConfig(env) {
  // Check names only: never inspect a competing credential's value.
  for (const key of [
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN',
    'ANTHROPIC_PROFILE', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
  ]) if (present(env, key)) fail(`conflicting_configuration:${key}`);
  const fields = {
    federation_rule_id: ['ANTHROPIC_FEDERATION_RULE_ID', /^fdrl_[A-Za-z0-9_-]+$/],
    organization_id: ['ANTHROPIC_ORGANIZATION_ID', /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i],
    service_account_id: ['ANTHROPIC_SERVICE_ACCOUNT_ID', /^svac_[A-Za-z0-9_-]+$/],
    workspace_id: ['ANTHROPIC_WORKSPACE_ID', /^wrkspc_[A-Za-z0-9_-]+$/],
  };
  const config = {};
  for (const [field, [key, pattern]] of Object.entries(fields)) {
    const value = env[key];
    if (!value && ['service_account_id', 'workspace_id'].includes(field)) continue;
    if (typeof value !== 'string' || value.length > 256 || !pattern.test(value)) {
      fail(`missing_or_invalid_configuration:${key}`);
    }
    config[field] = value;
  }
  return config;
}

function checkContext(env) {
  if (env.GITHUB_ACTIONS !== 'true' || env.GITHUB_EVENT_NAME !== 'workflow_dispatch'
    || env.GITHUB_REPOSITORY !== expected.repository || !expected.refs.includes(env.GITHUB_REF)
    || env.GITHUB_WORKFLOW_REF !== `${expected.workflow}@${env.GITHUB_REF}`
    || env.RUNNER_ENVIRONMENT !== 'github-hosted') {
    fail('untrusted_workflow_context');
  }
  const ownerId = env.GITHUB_REPOSITORY_OWNER_ID;
  const repositoryId = env.GITHUB_REPOSITORY_ID;
  if (!/^\d+$/.test(ownerId ?? '') || !/^\d+$/.test(repositoryId ?? '')) {
    fail('missing_or_invalid_repository_ids');
  }
  const [owner, repository] = expected.repository.split('/');
  return `repo:${owner}@${ownerId}/${repository}@${repositoryId}:environment:claude`;
}

function oidcUrl(env) {
  let url;
  try { url = new URL(env.ACTIONS_ID_TOKEN_REQUEST_URL); }
  catch { fail('missing_or_invalid_oidc_url'); }
  if (url.protocol !== 'https:' || !url.hostname.endsWith('.actions.githubusercontent.com')
    || url.username || url.password || url.port || url.hash) fail('untrusted_oidc_url');
  url.searchParams.set('audience', expected.audience);
  return url;
}

function checkIdentity(jwt, subject, env) {
  // Context check only; Anthropic verifies the signature and the trust rule.
  let claims;
  try {
    if (typeof jwt !== 'string' || jwt.length > 16384 || jwt.split('.').length !== 3) throw 0;
    claims = JSON.parse(Buffer.from(jwt.split('.')[1], 'base64url').toString());
  } catch { fail('invalid_oidc_response'); }
  if (claims?.iss !== 'https://token.actions.githubusercontent.com'
    || claims.sub !== subject || claims.aud !== expected.audience
    || claims.repository !== expected.repository || claims.ref !== env.GITHUB_REF
    || claims.environment !== 'claude' || claims.event_name !== 'workflow_dispatch'
    || claims.workflow_ref !== env.GITHUB_WORKFLOW_REF) fail('unexpected_oidc_claims');
}

async function requestJson(fetcher, stage, url, options = {}) {
  let response;
  try {
    response = await fetcher(url, {
      ...options, redirect: 'error', signal: AbortSignal.timeout(15000),
    });
  } catch { fail(`${stage}:network_or_redirect_failure`); }
  // Never include response bodies, headers, URLs or underlying error messages.
  if (!response.ok) throw new SmokeError(`${stage}:http_failure`, response.status);
  try { return await response.json(); }
  catch { fail(`${stage}:invalid_json`); }
}

export async function runSmoke(env, fetcher = fetch) {
  const config = checkConfig(env);
  const subject = checkContext(env);
  const url = oidcUrl(env);
  if (!env.ACTIONS_ID_TOKEN_REQUEST_TOKEN) fail('missing_oidc_permission');
  const identity = await requestJson(fetcher, 'oidc', url, {
    headers: { Authorization: `Bearer ${env.ACTIONS_ID_TOKEN_REQUEST_TOKEN}` },
  });
  checkIdentity(identity?.value, subject, env);
  const exchange = await requestJson(fetcher, 'exchange', 'https://api.anthropic.com/v1/oauth/token', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer',
      assertion: identity.value, ...config }),
  });
  if (typeof exchange?.access_token !== 'string' || !exchange.access_token.startsWith('sk-ant-oat01-')
    || exchange.token_type !== 'Bearer' || !Number.isFinite(exchange.expires_in)
    || exchange.expires_in <= 0) fail('exchange:invalid_response');
  const models = await requestJson(fetcher, 'models', 'https://api.anthropic.com/v1/models?limit=1', {
    headers: { Authorization: `Bearer ${exchange.access_token}`, 'anthropic-version': '2023-06-01' },
  });
  if (!Array.isArray(models?.data)) fail('models:invalid_response');
  return { configuration: 'valid', oidc: 'issued', exchange: 'succeeded', models: 'authorized',
    inference: 'not_attempted', mcp: 'not_attempted' };
}

export async function main(args, env, fetcher = fetch, log = console.log) {
  try {
    if (args.length !== 1 || !['--check-config', '--live'].includes(args[0])) fail('use_--check-config_or_--live');
    if (args[0] === '--check-config') {
      checkConfig(env);
      log(JSON.stringify({ configuration: 'valid', authentication: 'not_attempted' }));
    } else log(JSON.stringify(await runSmoke(env, fetcher)));
    return 0;
  } catch (error) {
    log(JSON.stringify({ result: 'failed', code: error instanceof SmokeError ? error.code : 'internal_failure',
      ...(error instanceof SmokeError && Number.isInteger(error.status) ? { status: error.status } : {}) }));
    return 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = await main(process.argv.slice(2), process.env);
}
