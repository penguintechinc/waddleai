import { screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  TOKEN,
  MACHINE_ID,
  ok,
  fail,
  okBody,
  listBody,
  policyRow,
  sandboxRow,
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

const PATH_POLICIES = `GET ${BASE}/policies`;

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

describe('AI sandbox page', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('shows disabled notice when API returns 404', async () => {
    renderAs('admin', defaultRoutes({ [PATH_POLICIES]: fail(404, { error: 'Not found' }) }));
    expect(await screen.findByText(/AI sandbox is not enabled on this server/i)).toBeInTheDocument();
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
  });

  it('shows field error from a 400 next to the editor', async () => {
    const put = vi.fn(fail(400, { error: 'Invalid policy document', field: 'network.endpoints[0].port' }));
    renderAs('admin', defaultRoutes({ [`PUT ${BASE}/policies`]: put }));
    fireEvent.click(await screen.findByRole('button', { name: 'global' }));
    const editor = await screen.findByRole('region', { name: 'Edit policy' });
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), {
      target: { value: '{"version": 1, "network": {"endpoints": [{"host": "a.example", "port": 0}]}}' },
    });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    const alert = await within(editor).findByRole('alert');
    expect(alert).toHaveTextContent('network.endpoints[0].port');
    expect(put).toHaveBeenCalledTimes(1);
  });

  it('reloads on 409 without discarding the draft', async () => {
    let revision = 3;
    const latest = policyRow({ revision: 5, document: { version: 1, network: { endpoints: [] } } });
    const routes = defaultRoutes({
      [PATH_POLICIES]: () => Promise.resolve({ status: 200, data: listBody([revision === 3 ? policyRow() : latest]) }),
      [`PUT ${BASE}/policies`]: vi.fn(({ body }) => {
        if (body.expected_revision === 5) {
          return Promise.resolve({ status: 200, data: okBody(latest, { action: 'updated' }) });
        }
        revision = 5;
        return Promise.reject(Object.assign(new Error('409'), { response: { status: 409, data: { error: 'Revision conflict' } } }));
      }),
    });
    renderAs('admin', routes);
    fireEvent.click(await screen.findByRole('button', { name: 'global' }));
    const editor = await screen.findByRole('region', { name: 'Edit policy' });
    const textarea = within(editor).getByLabelText('Policy document (JSON)');
    fireEvent.change(textarea, { target: { value: '{"version": 1, "resources": {"cpus": 2}}' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    expect(await within(editor).findByText(/latest saved revision is 5/i)).toBeInTheDocument();
    expect(within(editor).getByLabelText('Policy document (JSON)').value).toContain('"cpus": 2');
    expect(routes[`PUT ${BASE}/policies`]).toHaveBeenCalledTimes(1);
    fireEvent.click(within(editor).getByRole('button', { name: 'Save my draft over revision 5' }));
    await waitFor(() => expect(routes[`PUT ${BASE}/policies`]).toHaveBeenCalledTimes(2));
    expect(routes[`PUT ${BASE}/policies`].mock.calls[1][0].body.expected_revision).toBe(5);
  });

  it('shows enrollment token once and clears it on close', async () => {
    const routes = defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: ok(
        okBody({ id: 9, label: 'laptop', organization_id: 1, status: 'active', token: TOKEN }),
        201,
      ),
    });
    const { client } = renderAs('admin', routes);
    fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByDisplayValue(TOKEN)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByDisplayValue(TOKEN)).not.toBeInTheDocument());
    expect(document.body.textContent).not.toContain(TOKEN);
    const cached = JSON.stringify([
      client.getQueryCache().getAll().map((q) => q.state),
      client.getMutationCache().getAll().map((m) => m.state),
    ]);
    expect(cached).not.toContain(TOKEN);
    expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain(TOKEN);
  });

  it('shows pending stop', async () => {
    let stopped = false;
    const routes = defaultRoutes({
      [`GET ${BASE}/sandboxes`]: () => {
        const first = sandboxRow({ pending_stop: true, stop_requested_at: '2026-12-25T10:01:00' });
        const second = sandboxRow({ id: 6, sandbox_id: 'sbx-2', pending_stop: stopped });
        return Promise.resolve({ status: 200, data: listBody([first, second]) });
      },
      [`POST ${BASE}/machines/${MACHINE_ID}/sandboxes/sbx-2/stop`]: vi.fn(() => {
        stopped = true;
        return Promise.resolve({ status: 202, data: okBody({ machine_id: MACHINE_ID, sandbox_id: 'sbx-2', status: 'stop_requested' }) });
      }),
    });
    renderAs('admin', routes);
    fireEvent.click(await screen.findByRole('tab', { name: 'Sandboxes' }));
    expect(await screen.findByText('Stopping at next check-in')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Stop sandbox sbx-1' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Stop sandbox sbx-2' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop sandbox' }));
    await waitFor(() => expect(routes[`POST ${BASE}/machines/${MACHINE_ID}/sandboxes/sbx-2/stop`]).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getAllByText('Stopping at next check-in')).toHaveLength(2));
  });

  it('hides global policy edit without the ai_sandbox:admin scope', async () => {
    renderAs('resource_manager', defaultRoutes());
    fireEvent.click(await screen.findByRole('button', { name: 'global' }));
    const editor = await screen.findByRole('region', { name: 'Edit policy' });
    expect(within(editor).getByLabelText('Policy document (JSON)')).toHaveAttribute('readonly');
    expect(within(editor).queryByRole('button', { name: 'Save policy' })).not.toBeInTheDocument();
    expect(within(editor).getByText('Only a platform admin can edit the global policy.')).toBeInTheDocument();
  });

  it('confirms before revoke', async () => {
    const revoke = vi.fn(ok(okBody({ machine_id: MACHINE_ID, status: 'revoked' })));
    const routes = defaultRoutes({ [`POST ${BASE}/machines/${MACHINE_ID}/revoke`]: revoke });
    renderAs('admin', routes);
    fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke machine dev-laptop' }));
    const dialog = screen.getByRole('dialog', { name: 'Revoke machine?' });
    expect(dialog).toHaveTextContent('dev-laptop');
    expect(dialog).toHaveTextContent('Running sandboxes stop at the machine');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(revoke).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Revoke machine dev-laptop' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Revoke machine?' })).getByRole('button', { name: 'Revoke machine' }));
    await waitFor(() => expect(revoke).toHaveBeenCalledTimes(1));
  });
});
