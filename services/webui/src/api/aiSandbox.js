// Status-preserving client for the AI sandbox management API. adminApi.js drops HTTP status
// codes, and the page needs them (404 flag, 400 field, 409 conflict, 403), so it is not reused.
import axios from 'axios';

export const AI_SANDBOX_BASE = '/api/v1/ai-sandbox';

const FALLBACK_MESSAGES = {
  0: 'Could not reach the server. Check your connection and try again.',
  400: 'The server rejected this change.',
  403: 'You do not have permission to do this.',
  404: 'Not found.',
  409: 'This changed while you were editing.',
};

export class AiSandboxApiError extends Error {
  constructor(status, message, field) {
    super(message);
    this.name = 'AiSandboxApiError';
    this.status = status;
    this.field = field;
  }
}

/** Turn an axios rejection into an AiSandboxApiError. Only the server's short ``error`` string is shown. */
export function toApiError(error) {
  const status = error?.response?.status ?? 0;
  const data = error?.response?.data ?? {};
  const serverMessage = typeof data.error === 'string' ? data.error : '';
  const field = typeof data.field === 'string' ? data.field : undefined;
  return new AiSandboxApiError(status, serverMessage || FALLBACK_MESSAGES[status] || FALLBACK_MESSAGES[0], field);
}

/** Client errors are final, so React Query must not retry them (a 404 flag is not transient). */
export function retryUnlessClientError(failureCount, error) {
  if (error instanceof AiSandboxApiError && error.status >= 400 && error.status < 500) return false;
  return failureCount < 2;
}

async function run(request) {
  try {
    const response = await request();
    return response.data;
  } catch (error) {
    throw toApiError(error);
  }
}

const url = (path) => `${AI_SANDBOX_BASE}${path}`;

export const listPolicies = ({ page = 1, limit = 20 } = {}) =>
  run(() => axios.get(url('/policies'), { params: { page, limit } }));

export const getEffectivePolicy = ({ organization_id, team_id } = {}) =>
  run(() => axios.get(url('/policies/effective'), { params: { organization_id, team_id } })).then((b) => b.data);

export const listPolicyRevisions = (policyId, { page = 1, limit = 20 } = {}) =>
  run(() => axios.get(url(`/policies/${policyId}/revisions`), { params: { page, limit } }));

export const savePolicy = (body) => run(() => axios.put(url('/policies'), body));

/** DELETE needs the revision the caller saw; a stale one answers 409. */
export const deletePolicy = (policyId, expectedRevision) =>
  run(() => axios.delete(url(`/policies/${policyId}`), { params: { expected_revision: expectedRevision } }));

/** There is no get-by-id route, so a stale-save reload pages the list and matches ``scope_key``. */
export async function findPolicyByScope(scopeKey) {
  for (let page = 1; ; page += 1) {
    const body = await listPolicies({ page, limit: 1000 });
    const match = body.data.find((row) => row.scope_key === scopeKey);
    if (match) return match;
    if (page >= body.meta.pagination.pages) return null;
  }
}

export const listMachines = ({ page = 1, limit = 20, status } = {}) =>
  run(() => axios.get(url('/machines'), { params: { page, limit, status: status || undefined } }));

/** Every machine, across pages. The sandbox and audit pages name machines from this list. */
export const machineIndexKey = ['ai-sandbox', 'machines-index'];

export async function listAllMachines() {
  const rows = [];
  for (let page = 1; ; page += 1) {
    const body = await listMachines({ page, limit: 1000 });
    rows.push(...body.data);
    if (page >= body.meta.pagination.pages) return rows;
  }
}

export const revokeMachine = (machineId) => run(() => axios.post(url(`/machines/${machineId}/revoke`)));

export const listSandboxes = ({ page = 1, limit = 20, state } = {}) =>
  run(() => axios.get(url('/sandboxes'), { params: { page, limit, state: state || undefined } }));

export const requestSandboxStop = (machineId, sandboxId) =>
  run(() => axios.post(url(`/machines/${machineId}/sandboxes/${encodeURIComponent(sandboxId)}/stop`)));

export const listAudit = (params) => run(() => axios.get(url('/audit'), { params }));

/**
 * Create an enrollment token. Deliberately NOT a React Query mutation: the token must never enter
 * the query or mutation cache. The caller keeps it in component state only.
 */
export async function createEnrollmentToken(body) {
  try {
    const response = await axios.post(url('/enrollment-tokens'), body);
    return response.data.data;
  } catch (error) {
    throw toApiError(error);
  }
}
