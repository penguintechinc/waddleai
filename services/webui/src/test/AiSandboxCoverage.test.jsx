import { render, screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import AiSandbox from '../pages/AiSandbox';
import Pager from '../components/aiSandbox/Pager';
import StatusText from '../components/aiSandbox/StatusText';
import Dialog from '../components/aiSandbox/Dialog';
import { useAuth } from '../contexts/AuthContext';
import { BASE, MACHINE_ID, ok, fail, okBody, listBody, policyRow, installAxios, renderWithClient, userFor, defaultRoutes, effectiveBody } from './aiSandboxFixtures';

vi.mock('../pages/AiSandbox.css', () => ({}));
vi.mock('axios');
vi.mock('../contexts/AuthContext', () => ({ useAuth: vi.fn() }));

const PUT = `PUT ${BASE}/policies`;

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openGlobal() {
  fireEvent.click(await screen.findByRole('button', { name: 'global' }));
  return screen.findByRole('region', { name: 'Edit policy' });
}

describe('AI sandbox edge paths', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('pages with disabled ends and reports the requested page', () => {
    const onChange = vi.fn();
    const { rerender } = render(<Pager page={1} pages={3} onChange={onChange} />);
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
    expect(onChange).toHaveBeenCalledWith(2);
    rerender(<Pager page={3} pages={3} onChange={onChange} />);
    expect(screen.getByRole('button', { name: 'Next page' })).toBeDisabled();
    rerender(<Pager page={2} pages={3} onChange={onChange} disabled />);
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
  });

  it('labels an unknown machine status', () => {
    render(<StatusText status={undefined} />);
    expect(screen.getByText('Unknown')).toHaveClass('ai-status-unknown');
  });

  it('closes a bare dialog on Escape and ignores other keys', () => {
    const onClose = vi.fn();
    render(<Dialog title="Bare" onClose={onClose}><p>text</p></Dialog>);
    const dialog = screen.getByRole('dialog', { name: 'Bare' });
    fireEvent.keyDown(dialog, { key: 'Enter' });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('asks for an organization before previewing as an admin, and shows preview errors', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/effective`]: fail(400, { error: 'organization_id is required' }) }));
    await screen.findByRole('button', { name: 'global' });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Enter an organization ID to preview.');
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '4' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('organization_id is required');
  });

  it('previews for a non-admin without sending an organization, and shows a fully set policy', async () => {
    const effective = vi.fn(ok(effectiveBody({ unset_fields: [] })));
    renderAs('resource_manager', defaultRoutes({ [`GET ${BASE}/policies/effective`]: effective }));
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview team ID'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText('Every field is set by the global or organisation policy.')).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(`${BASE}/policies/effective`, { params: { organization_id: undefined, team_id: '5' } });
  });

  it('reports a conflict whose latest revision cannot be loaded, and offers no save', async () => {
    let listCalls = 0;
    const routes = defaultRoutes({
      [PUT]: fail(409, { error: 'Revision conflict' }),
      [`GET ${BASE}/policies`]: () => {
        listCalls += 1;
        return listCalls === 1 ? ok(listBody([policyRow()]))() : fail(500, { error: 'boom' })();
      },
    });
    renderAs('admin', routes);
    const editor = await openGlobal();
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    expect(await within(editor).findByText('Could not load the latest revision. Your draft is kept. Try again before saving.')).toBeInTheDocument();
    expect(within(editor).queryByRole('button', { name: /Save my draft/ })).not.toBeInTheDocument();
  });

  it('adopts the latest revision after a conflict when the user chooses it', async () => {
    let revision = 3;
    const latest = policyRow({ revision: 6, document: { version: 1, resources: { mem_mib: 256 } } });
    const routes = defaultRoutes({
      [`GET ${BASE}/policies`]: () => Promise.resolve({ status: 200, data: listBody([revision === 3 ? policyRow() : latest]) }),
      [PUT]: vi.fn(() => {
        revision = 6;
        return Promise.reject(Object.assign(new Error('409'), { response: { status: 409, data: { error: 'Revision conflict' } } }));
      }),
    });
    renderAs('admin', routes);
    const editor = await openGlobal();
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1}' } });
    fireEvent.click(within(editor).getByRole('button', { name: 'Save policy' }));
    fireEvent.click(await within(editor).findByRole('button', { name: 'Discard my draft and use revision 6' }));
    expect(within(editor).getByLabelText('Policy document (JSON)').value).toContain('"mem_mib": 256');
    expect(within(editor).getByRole('button', { name: 'Save policy' })).toBeInTheDocument();
  });

  it('shows a delete refusal inside the confirm dialog and closes on cancel', async () => {
    renderAs('admin', defaultRoutes({ [`DELETE ${BASE}/policies/1`]: fail(403, { error: 'Forbidden' }) }));
    const editor = await openGlobal();
    fireEvent.click(within(editor).getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Delete policy?' })).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog', { name: 'Delete policy?' })).not.toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Delete policy?' })).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText('You do not have permission to change this policy.')).toBeInTheDocument();
  });

  it('creates a team policy as a non-admin without sending an organization', async () => {
    const put = vi.fn(ok(okBody(policyRow({ id: 12, scope_type: 'team', scope_key: 'team:5', team_id: 5 }), { action: 'created' }), 201));
    renderAs('resource_manager', defaultRoutes({ [PUT]: put }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    expect(screen.queryByRole('option', { name: 'global' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'team' } });
    fireEvent.change(screen.getByLabelText('Team ID'), { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0][0].body).toEqual({ scope_type: 'team', document: { version: 1 }, team_id: 5, expected_revision: 0 });
  });

  it('shows the revision history retry and the cancel path on the enrollment dialog', async () => {
    let historyCalls = 0;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/1/revisions`]: () => {
        historyCalls += 1;
        return historyCalls === 1 ? fail(500, { error: 'boom' })() : ok(listBody([]))();
      },
    }));
    const editor = await openGlobal();
    // The first 500 is retried by React Query with backoff, so the second call succeeds.
    expect(await within(editor).findByText('No revisions yet.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(historyCalls).toBe(2);
    fireEvent.click(screen.getByRole('tab', { name: 'Machines' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('cancels a stop from the confirm dialog', async () => {
    const stop = vi.fn(fail(500, { error: 'boom' }));
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/machines/${MACHINE_ID}/sandboxes/sbx-1/stop`]: stop }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Sandboxes' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop sandbox sbx-1' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }));
    expect(stop).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});
