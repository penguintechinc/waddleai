import { screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  ok,
  fail,
  okBody,
  listBody,
  policyRow,
  installAxios,
  renderWithClient,
  userFor,
  defaultRoutes,
} from './aiSandboxFixtures';

vi.mock('../pages/AiSandbox.css', () => ({}));
vi.mock('axios');
import axios from 'axios';

vi.mock('../contexts/AuthContext', () => ({
  useAuth: vi.fn(),
}));

const PUT = `PUT ${BASE}/policies`;
const orgRow = policyRow({
  id: 2,
  scope_type: 'org',
  scope_key: 'org:1',
  organization_id: 1,
  revision: 2,
  document: { version: 1, resources: { cpus: 2 } },
});
const twoPolicies = () => defaultRoutes({ [`GET ${BASE}/policies`]: ok(listBody([policyRow(), orgRow])) });

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openScope(name) {
  fireEvent.click(await screen.findByRole('button', { name }));
  return screen.findByRole('region', { name: 'Edit policy' });
}

function editorText(editor) {
  return within(editor).getByLabelText('Policy document (JSON)').value;
}

describe('AI sandbox policies tab', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('shows unset fields prominently in the effective preview', async () => {
    renderAs('admin', defaultRoutes());
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText(/Not set by the global or organisation policy: resources\.cpus, network\.endpoints\. A blank field means no limit/)).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(`${BASE}/policies/effective`, expect.objectContaining({ params: expect.objectContaining({ organization_id: '1' }) }));
  });

  it('says that an endpoint with no programs allows any program and that lower scopes only tighten', async () => {
    renderAs('admin', defaultRoutes());
    const editor = await openScope('global');
    expect(within(editor).getByText(/no programs listed allows ANY program/)).toBeInTheDocument();
    expect(within(editor).getByText(/lower scope can only tighten/i)).toBeInTheDocument();
  });

  it('rejects invalid JSON before anything is sent', async () => {
    const put = vi.fn(ok(okBody(policyRow())));
    renderAs('admin', defaultRoutes({ [PUT]: put }));
    const editor = await openScope('global');
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1,' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    expect(await within(editor).findByRole('alert')).toHaveTextContent(/not valid JSON/i);
    expect(put).not.toHaveBeenCalled();
  });

  it('sends expected_revision when saving an existing policy', async () => {
    const put = vi.fn(ok(okBody(policyRow({ revision: 4 }), { action: 'updated' })));
    renderAs('admin', defaultRoutes({ [PUT]: put }));
    const editor = await openScope('global');
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1, "resources": {"cpus": 3}}' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0][0].body).toEqual({
      scope_type: 'global',
      document: { version: 1, resources: { cpus: 3 } },
      expected_revision: 3,
    });
  });

  it('creates a new org policy with expected_revision 0', async () => {
    const put = vi.fn(ok(okBody(policyRow({ id: 9, scope_type: 'org', scope_key: 'org:2', organization_id: 2 }), { action: 'created' }), 201));
    renderAs('admin', defaultRoutes({ [PUT]: put }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'org' } });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0][0].body).toEqual({ scope_type: 'org', organization_id: 2, document: { version: 1 }, expected_revision: 0 });
  });

  it('asks before discarding a dirty draft when switching scope', async () => {
    renderAs('admin', twoPolicies());
    const editor = await openScope('global');
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1, "resources": {"mem_mib": 512}}' } });
    fireEvent.click(screen.getByRole('button', { name: 'org:1' }));
    const dialog = screen.getByRole('dialog', { name: 'Discard unsaved changes?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep editing' }));
    expect(editorText(screen.getByRole('region', { name: 'Edit policy' }))).toContain('mem_mib');
    fireEvent.click(screen.getByRole('button', { name: 'org:1' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Discard unsaved changes?' })).getByRole('button', { name: 'Discard changes' }));
    await waitFor(() => expect(editorText(screen.getByRole('region', { name: 'Edit policy' }))).toContain('"cpus": 2'));
  });

  it('asks before discarding a dirty draft when switching tab', async () => {
    renderAs('admin', defaultRoutes());
    const editor = await openScope('global');
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1, "resources": {"cpus": 8}}' } });
    fireEvent.click(screen.getByRole('tab', { name: 'Machines' }));
    expect(screen.getByRole('dialog', { name: 'Discard unsaved changes?' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Policies' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Discard changes' }));
    expect(await screen.findByRole('button', { name: 'Create enrollment token' })).toBeInTheDocument();
  });

  it('loads a past revision into the editor only after the user chooses it', async () => {
    renderAs('admin', defaultRoutes());
    const editor = await openScope('global');
    fireEvent.click(await within(editor).findByRole('button', { name: 'Use this version' }));
    await waitFor(() => expect(editorText(editor)).toContain('api.example.com'));
    expect(within(editor).getByRole('button', { name: 'Save policy' })).toBeEnabled();
  });

  it('confirms before deleting a policy and keeps the history', async () => {
    const del = vi.fn(ok(okBody({ id: 1 })));
    renderAs('admin', defaultRoutes({ [`DELETE ${BASE}/policies/1`]: del }));
    const editor = await openScope('global');
    fireEvent.click(within(editor).getByRole('button', { name: 'Delete policy' }));
    const dialog = screen.getByRole('dialog', { name: 'Delete policy?' });
    expect(dialog).toHaveTextContent('Its history is kept');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(del).toHaveBeenCalledTimes(1));
  });

  it('shows a 403 from the API clearly', async () => {
    renderAs('admin', defaultRoutes({ [PUT]: fail(403, { error: 'Forbidden' }) }));
    const editor = await openScope('global');
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    expect(await within(editor).findByRole('alert')).toHaveTextContent(/do not have permission/i);
  });

  it('shows the history loading error without an empty history message', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/1/revisions`]: fail(500, { error: 'boom' }) }));
    const editor = await openScope('global');
    // React Query retries server errors with backoff before showing the error.
    expect(await within(editor).findByText('Could not load the revision history.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(within(editor).queryByText('No revisions yet.')).not.toBeInTheDocument();
  });

  it('treats a 404 on history as no revisions yet, not as a feature outage', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/1/revisions`]: fail(404, { error: 'Not found' }) }));
    const editor = await openScope('global');
    expect(await within(editor).findByText('No revisions yet.')).toBeInTheDocument();
    expect(screen.queryByText(/not enabled on this server/i)).not.toBeInTheDocument();
  });
});
