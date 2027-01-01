// Shared fixtures for the AI sandbox page tests. Response bodies are copied from the Management
// API route code (services/management/app/api/v1/ai_sandbox_*.py), not from memory.
import { render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

export const BASE = '/api/v1/ai-sandbox';
export const MACHINE_ID = '3f1c2a5e-8b7d-4c1a-9e2f-0a1b2c3d4e5f';
export const MACHINE_ID_2 = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';
export const TOKEN = 'wadd_enroll_TESTTOKEN_0123456789abcdef';

const TIMESTAMP = '2026-12-25T10:00:00.000000';

/** One row of ``_policy_out`` as the policies list returns it. */
export function policyRow(over = {}) {
  return {
    id: 1,
    scope_type: 'global',
    scope_key: 'global',
    organization_id: null,
    team_id: null,
    revision: 3,
    document: {
      version: 1,
      network: { endpoints: [{ host: 'api.example.com', port: 443, binaries: ['/usr/bin/curl'] }] },
    },
    updated_by: 7,
    updated_at: '2026-12-24T10:00:00.123456',
    ...over,
  };
}

/** The envelope ``listing`` routes answer with: ``{status, data, meta: {total, timestamp, pagination}}``. */
export function listBody(data, { page = 1, limit = 100, total = data.length } = {}) {
  const pages = Math.max(1, Math.ceil(total / limit));
  return {
    status: 'success',
    data,
    meta: { total, timestamp: TIMESTAMP, pagination: { page, limit, total, pages } },
  };
}

/** The envelope ``ok_response`` answers with for single objects: ``{status, data, meta}``. */
export function okBody(data, meta = {}) {
  return { status: 'success', data, meta: { timestamp: TIMESTAMP, ...meta } };
}

/** One row of ``_machine_out``. ``policy_current`` is true, false or null (unknown); applied_etag is never used to infer it. */
export function machineRow(over = {}) {
  return {
    machine_id: MACHINE_ID,
    name: 'dev-laptop',
    platform: 'linux/amd64',
    module_version: '1.4.0',
    organization_id: 1,
    team_id: null,
    status: 'active',
    last_seen_at: '2026-12-25T09:58:00',
    created_at: '2026-12-01T08:00:00',
    revoked_at: null,
    applied_etag: 'sha256:0123456789abcdef',
    last_error: null,
    policy_current: true,
    ...over,
  };
}

/** One row of ``_sandbox`` list items in ``ai_sandbox_sandboxes.py``. */
export function sandboxRow(over = {}) {
  return {
    id: 5,
    sandbox_id: 'sbx-1',
    machine_id: MACHINE_ID,
    organization_id: 1,
    agent: 'claude-code',
    state: 'running',
    pending_stop: false,
    started_at: '2026-12-25T09:00:00',
    stop_requested_at: null,
    updated_at: '2026-12-25T09:59:00',
    ...over,
  };
}

/** One row of ``_search`` items in ``ai_sandbox_audit_admin.py``. */
export function auditRow(over = {}) {
  return {
    id: 11,
    machine_id: MACHINE_ID,
    organization_id: 1,
    event_id: 'evt-1',
    occurred_at: '2026-12-25T09:30:00',
    sandbox_id: 'sbx-1',
    host: 'blocked.example.net',
    port: 443,
    binary_path: '/usr/bin/curl',
    allowed: false,
    matched_rule: 'network.endpoints',
    reason: 'no matching endpoint',
    received_at: '2026-12-25T09:30:01',
    ...over,
  };
}

/** Body of ``GET /policies/effective``: ``{document, etag, unset_fields}``. */
export function effectiveBody(over = {}) {
  return okBody({
    document: { version: 1, network: { endpoints: [] } },
    etag: 'sha256:0123456789abcdef',
    unset_fields: ['resources.cpus', 'network.endpoints'],
    ...over,
  });
}

/** Build an axios-shaped rejection, as axios raises for a non-2xx response. */
export function httpError(status, data = {}) {
  const error = new Error(`Request failed with status code ${status}`);
  error.response = { status, data };
  return error;
}

/** A route handler that answers with ``body`` and ``status``. */
export const ok = (body, status = 200) => () => Promise.resolve({ status, data: body });

/** A route handler that rejects the way axios does for a non-2xx answer. */
export const fail = (status, data = {}) => () => Promise.reject(httpError(status, data));

/**
 * Route axios's mocked verbs by "METHOD url" to handlers. A handler gets
 * ``{ config, body }`` and returns a promise. An unmocked call rejects with a 500 that names it.
 */
export function installAxios(axios, routes) {
  const dispatch = (method) => (url, second, third) => {
    const handler = routes[`${method} ${url}`];
    if (!handler) {
      return Promise.reject(httpError(500, { error: `unmocked ${method} ${url}` }));
    }
    const hasBody = method === 'POST' || method === 'PUT';
    const config = hasBody ? third : second;
    const body = hasBody ? second : undefined;
    return handler({ config, body, url });
  };
  axios.get.mockImplementation(dispatch('GET'));
  axios.post.mockImplementation(dispatch('POST'));
  axios.put.mockImplementation(dispatch('PUT'));
  axios.delete.mockImplementation(dispatch('DELETE'));
}

/** Render ``ui`` inside a fresh QueryClient, returned so tests can inspect its caches. */
export function renderWithClient(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  const utils = render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
  return { client, ...utils };
}

/** The signed-in user the page sees. ``role`` drives display only; the API is the authority. */
export function userFor(role = 'admin') {
  return { id: 7, username: 'ops-user', role, organization_id: 1 };
}

/** The full read surface the page needs, with sensible defaults that a test can override. */
export function defaultRoutes(overrides = {}) {
  return {
    [`GET ${BASE}/policies`]: ok(listBody([policyRow()])),
    [`GET ${BASE}/policies/effective`]: ok(effectiveBody()),
    [`GET ${BASE}/policies/1/revisions`]: ok(
      listBody([
        {
          id: 4,
          policy_id: 1,
          revision: 3,
          scope_key: 'global',
          organization_id: null,
          document: policyRow().document,
          deleted: false,
          changed_by: 7,
          created_at: '2026-12-24T10:00:00.123456',
        },
      ]),
    ),
    [`GET ${BASE}/machines`]: ok(listBody([machineRow()])),
    [`GET ${BASE}/sandboxes`]: ok(listBody([sandboxRow()])),
    [`GET ${BASE}/audit`]: ok(listBody([auditRow()])),
    ...overrides,
  };
}
