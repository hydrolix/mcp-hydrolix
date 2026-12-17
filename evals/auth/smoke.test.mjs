import { describe, expect, test } from 'bun:test';
import { checkConfig, expected, main, runSmoke } from './smoke.mjs';

// Synthetic strings only. No process environment, credential files, or network.
const config = {
  ANTHROPIC_FEDERATION_RULE_ID: 'fdrl_synthetic',
  ANTHROPIC_ORGANIZATION_ID: '00000000-0000-0000-0000-000000000000',
  ANTHROPIC_SERVICE_ACCOUNT_ID: 'svac_synthetic',
  ANTHROPIC_WORKSPACE_ID: 'wrkspc_synthetic',
};
const env = {
  ...config, GITHUB_ACTIONS: 'true', GITHUB_EVENT_NAME: 'workflow_dispatch',
  GITHUB_REPOSITORY: expected.repository, GITHUB_REF: 'refs/heads/main',
  GITHUB_REPOSITORY_OWNER_ID: '10001', GITHUB_REPOSITORY_ID: '20002',
  GITHUB_WORKFLOW_REF: `${expected.workflow}@refs/heads/main`, RUNNER_ENVIRONMENT: 'github-hosted',
  ACTIONS_ID_TOKEN_REQUEST_URL: 'https://example.actions.githubusercontent.com/idtoken?api-version=2.0',
  ACTIONS_ID_TOKEN_REQUEST_TOKEN: 'synthetic-runner-token',
};
const claims = {
  iss: 'https://token.actions.githubusercontent.com',
  sub: `repo:${expected.repository.replace('/', '@10001/')}@20002:environment:claude`,
  aud: expected.audience, repository: expected.repository, ref: env.GITHUB_REF,
  workflow_ref: env.GITHUB_WORKFLOW_REF, environment: 'claude', event_name: 'workflow_dispatch',
};
const jwt = (overrides = {}) => `synthetic.${Buffer.from(JSON.stringify({ ...claims, ...overrides })).toString('base64url')}.synthetic`;
const exchange = { access_token: 'sk-ant-oat01-SYNTHETIC-NOT-A-CREDENTIAL', token_type: 'Bearer', expires_in: 600 };
const response = (data) => ({ ok: true, json: async () => data });
function mock(responses = [response({ value: jwt() }), response(exchange), response({ data: [] })]) {
  const calls = [];
  return { calls, fetcher: async (url, options) => {
    calls.push({ url: String(url), options });
    if (calls.length > responses.length) throw new Error('Unexpected request');
    return responses[calls.length - 1];
  } };
}

describe('credential-free local checks', () => {
  test('configuration check does not authenticate or reveal IDs', async () => {
    const { calls, fetcher } = mock();
    const output = [];
    expect(await main(['--check-config'], config, fetcher, (line) => output.push(line))).toBe(0);
    expect(calls).toHaveLength(0);
    expect(output).toEqual(['{"configuration":"valid","authentication":"not_attempted"}']);
    expect(checkConfig({ ...config, ANTHROPIC_SERVICE_ACCOUNT_ID: '', ANTHROPIC_WORKSPACE_ID: '' }))
      .toEqual({ federation_rule_id: config.ANTHROPIC_FEDERATION_RULE_ID, organization_id: config.ANTHROPIC_ORGANIZATION_ID });
  });

  test('conflicting credentials are refused without reading their values', () => {
    const conflicting = { ...config };
    Object.defineProperty(conflicting, 'CLAUDE_CODE_OAUTH_TOKEN', { get() { throw new Error('Credential was read'); } });
    expect(() => checkConfig(conflicting)).toThrow('conflicting_configuration:CLAUDE_CODE_OAUTH_TOKEN');
    expect(() => checkConfig({ ...config, ANTHROPIC_API_KEY: '' })).toThrow('conflicting_configuration:ANTHROPIC_API_KEY');
  });

  test('validates each required identifier before accessing OIDC credentials', async () => {
    for (const key of ['ANTHROPIC_FEDERATION_RULE_ID', 'ANTHROPIC_ORGANIZATION_ID']) {
      const input = { ...env, [key]: '' };
      Object.defineProperty(input, 'ACTIONS_ID_TOKEN_REQUEST_TOKEN', {
        get() { throw new Error('Credential was read'); },
      });
      const { calls, fetcher } = mock();
      await expect(runSmoke(input, fetcher)).rejects.toThrow(`missing_or_invalid_configuration:${key}`);
      expect(calls).toHaveLength(0);
    }
  });

  test('allows manual main and exact smoke branch with matching workflow and OIDC claims', async () => {
    for (const ref of ['refs/heads/main', 'refs/heads/emanb29/claude-federation-smoke']) {
      const workflow = `${expected.workflow}@${ref}`;
      const { calls, fetcher } = mock([
        response({ value: jwt({ ref, workflow_ref: workflow }) }), response(exchange), response({ data: [] }),
      ]);
      expect((await runSmoke({ ...env, GITHUB_REF: ref, GITHUB_WORKFLOW_REF: workflow }, fetcher)).models)
        .toBe('authorized');
      expect(calls).toHaveLength(3);
    }
  });

  test('rejects untrusted branch contexts and cross-ref assertions', async () => {
    const ref = 'refs/heads/emanb29/claude-federation-smoke';
    const workflow = `${expected.workflow}@${ref}`;
    const branchEnv = { ...env, GITHUB_REF: ref, GITHUB_WORKFLOW_REF: workflow };
    for (const change of [
      { GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_EVENT_NAME: 'pull_request_target' },
      { GITHUB_EVENT_NAME: 'push' }, { GITHUB_REPOSITORY: 'fork/mcp-hydrolix' },
      { GITHUB_REF: `${ref}-other`, GITHUB_WORKFLOW_REF: `${workflow}-other` },
      { GITHUB_REF: 'refs/pull/169/merge' }, { GITHUB_WORKFLOW_REF: env.GITHUB_WORKFLOW_REF },
      { GITHUB_REF: env.GITHUB_REF },
    ]) {
      const { calls, fetcher } = mock();
      await expect(runSmoke({ ...branchEnv, ...change }, fetcher)).rejects.toThrow('untrusted_workflow_context');
      expect(calls).toHaveLength(0);
    }
    for (const change of [
      { ref: env.GITHUB_REF }, { workflow_ref: env.GITHUB_WORKFLOW_REF },
      { ref: env.GITHUB_REF, workflow_ref: env.GITHUB_WORKFLOW_REF },
    ]) {
      const { calls, fetcher } = mock([response({ value: jwt({ ref, workflow_ref: workflow, ...change }) })]);
      await expect(runSmoke(branchEnv, fetcher)).rejects.toThrow('unexpected_oidc_claims');
      expect(calls).toHaveLength(1);
    }
  });

  test('requires explicit mode, complete configuration and trusted job before networking', async () => {
    for (const [args, input] of [
      [[], env], [['--live'], {}], [['--live'], { ...env, GITHUB_EVENT_NAME: 'pull_request' }],
      [['--live'], { ...env, GITHUB_REF: 'refs/heads/unreviewed' }],
      [['--live'], { ...env, GITHUB_REPOSITORY: 'fork/mcp-hydrolix' }],
      [['--live'], { ...env, GITHUB_WORKFLOW_REF: 'another-workflow' }],
      [['--live'], { ...env, GITHUB_REPOSITORY_OWNER_ID: undefined }],
      [['--live'], { ...env, GITHUB_REPOSITORY_ID: 'invalid' }],
      [['--live'], { ...env, RUNNER_ENVIRONMENT: 'self-hosted' }],
      [['--live'], { ...env, ACTIONS_ID_TOKEN_REQUEST_TOKEN: '' }],
    ]) {
      const { calls, fetcher } = mock();
      expect(await main(args, input, fetcher, () => {})).toBe(1);
      expect(calls).toHaveLength(0);
    }
  });

  test('cannot send runner credential to arbitrary hosts or unsafe URLs', async () => {
    for (const url of ['https://evil.example/token', 'http://example.actions.githubusercontent.com/token',
      'https://example.actions.githubusercontent.com.evil.example/token',
      'https://user:pass@example.actions.githubusercontent.com/token',
      'https://example.actions.githubusercontent.com:8443/token', 'not-a-url']) {
      const { calls, fetcher } = mock();
      expect(await main(['--live'], { ...env, ACTIONS_ID_TOKEN_REQUEST_URL: url }, fetcher, () => {})).toBe(1);
      expect(calls).toHaveLength(0);
    }
  });

  test('uses only OIDC, token exchange and Models API with redirects disabled', async () => {
    const { calls, fetcher } = mock();
    const result = await runSmoke(env, fetcher);
    expect(result).toEqual({ configuration: 'valid', oidc: 'issued', exchange: 'succeeded',
      models: 'authorized', inference: 'not_attempted', mcp: 'not_attempted' });
    expect(calls).toHaveLength(3);
    expect(new URL(calls[0].url).searchParams.get('audience')).toBe(expected.audience);
    expect(calls[1].url).toBe('https://api.anthropic.com/v1/oauth/token');
    expect(JSON.parse(calls[1].options.body)).toEqual({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer',
      assertion: jwt(), ...checkConfig(config) });
    expect(calls[2].url).toBe('https://api.anthropic.com/v1/models?limit=1');
    expect(calls[2].options.headers.Authorization).toBe(`Bearer ${exchange.access_token}`);
    expect(calls.every(({ options }) => options.redirect === 'error' && options.signal instanceof AbortSignal)).toBe(true);
    expect(JSON.stringify(result)).not.toContain(exchange.access_token);
  });

  test('refuses legacy or wrong OIDC claims before exchanging', async () => {
    for (const change of [{ sub: `repo:${expected.repository}:environment:claude` },
      { sub: claims.sub.replace('@20002:', '@99999:') },
      { environment: 'other' }, { aud: 'https://evil.example' }, { ref: 'refs/heads/feature' },
      { event_name: 'pull_request' }, { workflow_ref: 'other' }]) {
      const { calls, fetcher } = mock([response({ value: jwt(change) })]);
      await expect(runSmoke(env, fetcher)).rejects.toThrow('unexpected_oidc_claims');
      expect(calls).toHaveLength(1);
    }
  });

  test('HTTP failures stop immediately, are not retried, and never read error bodies', async () => {
    for (const stage of [0, 1, 2]) {
      const responses = [response({ value: jwt() }), response(exchange), response({ data: [] })];
      responses[stage] = { ok: false, status: 401, json: () => { throw new Error('Do not read error body'); } };
      const { calls, fetcher } = mock(responses);
      const output = [];
      expect(await main(['--live'], env, fetcher, (line) => output.push(line))).toBe(1);
      expect(calls).toHaveLength(stage + 1);
      expect(output).toEqual([JSON.stringify({ result: 'failed', code: `${['oidc', 'exchange', 'models'][stage]}:http_failure`, status: 401 })]);
    }
  });

  test('malformed responses and transport exceptions cannot leak credentials', async () => {
    for (const fetcher of [
      async () => { throw new Error(exchange.access_token); },
      async () => ({ ok: true, json: async () => { throw new Error(exchange.access_token); } }),
      mock([response({ value: exchange.access_token })]).fetcher,
      mock([response({ value: jwt() }), response({ ...exchange, token_type: 'wrong' })]).fetcher,
      mock([response({ value: jwt() }), response(exchange), response({ error: exchange.access_token })]).fetcher,
    ]) {
      const output = [];
      expect(await main(['--live'], env, fetcher, (line) => output.push(line))).toBe(1);
      expect(output.join('')).not.toContain(exchange.access_token);
      expect(output.join('')).not.toContain(env.ACTIONS_ID_TOKEN_REQUEST_TOKEN);
    }
  });
});
