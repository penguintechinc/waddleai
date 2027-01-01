import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import {
  AiSandboxApiError,
  createEnrollmentToken,
  findPolicyByScope,
  getEffectivePolicy,
  requestSandboxStop,
  retryUnlessClientError,
  toApiError,
} from '../api/aiSandbox';
import { BASE, MACHINE_ID, TOKEN, installAxios, listBody, ok, policyRow, fail, effectiveBody, httpError } from './aiSandboxFixtures';

vi.mock('axios');

describe('AI sandbox API client', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps the server error string and field, and falls back by status', () => {
    const served = toApiError(httpError(400, { error: 'Invalid policy document', field: 'resources.cpus' }));
    expect(served).toBeInstanceOf(AiSandboxApiError);
    expect(served.status).toBe(400);
    expect(served.message).toBe('Invalid policy document');
    expect(served.field).toBe('resources.cpus');

    const bare = toApiError(httpError(404, {}));
    expect(bare.status).toBe(404);
    expect(bare.message).toBe('Not found.');
    expect(bare.field).toBeUndefined();
  });

  it('reports a network failure as status 0 with a connection message', () => {
    const error = toApiError(new Error('Network Error'));
    expect(error.status).toBe(0);
    expect(error.message).toMatch(/Could not reach the server/);
  });

  it('ignores non-string error bodies', () => {
    const error = toApiError(httpError(500, { error: { nested: true }, field: 7 }));
    expect(error.message).toMatch(/Could not reach the server/);
    expect(error.field).toBeUndefined();
  });

  it('never retries a client error and retries server errors at most twice', () => {
    expect(retryUnlessClientError(0, toApiError(httpError(404)))).toBe(false);
    expect(retryUnlessClientError(0, toApiError(httpError(409)))).toBe(false);
    expect(retryUnlessClientError(0, toApiError(httpError(503)))).toBe(true);
    expect(retryUnlessClientError(2, toApiError(httpError(503)))).toBe(false);
    expect(retryUnlessClientError(1, new Error('plain'))).toBe(true);
  });

  it('pages policy lookups until the scope key is found', async () => {
    const first = listBody([policyRow({ id: 1, scope_key: 'org:1' })], { page: 1, limit: 1000, total: 1500 });
    const second = listBody([policyRow({ id: 2, scope_key: 'org:9', revision: 8 })], { page: 2, limit: 1000, total: 1500 });
    installAxios(axios, {
      [`GET ${BASE}/policies`]: vi.fn(({ config }) => ok(config.params.page === 1 ? first : second)()),
    });
    const found = await findPolicyByScope('org:9');
    expect(found.revision).toBe(8);
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it('returns null when no page holds the scope key', async () => {
    installAxios(axios, { [`GET ${BASE}/policies`]: ok(listBody([policyRow()])) });
    expect(await findPolicyByScope('org:404')).toBeNull();
  });

  it('url-encodes the sandbox id when requesting a stop', async () => {
    installAxios(axios, {
      [`POST ${BASE}/machines/${MACHINE_ID}/sandboxes/a%2Fb/stop`]: ok({ status: 'success', data: {} }, 202),
    });
    await requestSandboxStop(MACHINE_ID, 'a/b');
    expect(axios.post).toHaveBeenCalledWith(`${BASE}/machines/${MACHINE_ID}/sandboxes/a%2Fb/stop`);
  });

  it('returns the effective policy payload', async () => {
    installAxios(axios, { [`GET ${BASE}/policies/effective`]: ok(effectiveBody()) });
    const data = await getEffectivePolicy({ organization_id: '2' });
    expect(data.etag).toBe('sha256:0123456789abcdef');
  });

  it('surfaces a rejected preview as an AiSandboxApiError', async () => {
    installAxios(axios, { [`GET ${BASE}/policies/effective`]: fail(400, { error: 'organization_id required' }) });
    await expect(getEffectivePolicy({})).rejects.toMatchObject({ status: 400, message: 'organization_id required' });
  });

  it('creates an enrollment token directly and maps failures without echoing secrets', async () => {
    installAxios(axios, {
      [`POST ${BASE}/enrollment-tokens`]: ok({ status: 'success', data: { token: TOKEN } }, 201),
    });
    const created = await createEnrollmentToken({ label: 'x', expires_in_hours: 24, organization_id: 1 });
    expect(created.token).toBe(TOKEN);

    installAxios(axios, { [`POST ${BASE}/enrollment-tokens`]: fail(403, { error: 'Forbidden' }) });
    await expect(createEnrollmentToken({ label: 'x' })).rejects.toMatchObject({ status: 403, message: 'Forbidden' });
  });
});
