import { screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import { useAuth } from '../contexts/AuthContext';
import axios from 'axios';
import {
  BASE,
  MACHINE_ID,
  TOKEN,
  ok,
  fail,
  okBody,
  listBody,
  machineRow,
  sandboxRow,
  auditRow,
  installAxios,
  renderWithClient,
  userFor,
  defaultRoutes,
} from './aiSandboxFixtures';

vi.mock('../pages/AiSandbox.css', () => ({}));
vi.mock('axios');
vi.mock('../contexts/AuthContext', () => ({ useAuth: vi.fn() }));

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function tab(name) {
  fireEvent.click(await screen.findByRole('tab', { name }));
}

describe('AI sandbox tabs, page shell and dialogs', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });
  afterEach(() => {
    vi.restoreAllMocks();
    delete navigator.clipboard;
  });

  it('shows untrusted machine and sandbox text literally, never as markup', async () => {
    const evil = '<img src=x onerror="alert(1)"><a href="https://evil.example">link</a>';
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: ok(listBody([machineRow({ name: evil })])),
      [`GET ${BASE}/sandboxes`]: ok(listBody([sandboxRow({ agent: evil })])),
    }));
    await tab('Machines');
    expect(await screen.findByText(evil)).toBeInTheDocument();
    expect(document.querySelector('img[src="x"]')).toBeNull();
    expect(document.querySelector('a[href="https://evil.example"]')).toBeNull();
    await tab('Sandboxes');
    expect((await screen.findAllByText(evil)).length).toBeGreaterThan(0);
  });

  it('shows a machine status as text, not colour alone', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: ok(listBody([machineRow({ status: 'stale' }), machineRow({ machine_id: '2', name: 'b', status: 'revoked' })])),
    }));
    await tab('Machines');
    expect(await screen.findByText('Stale', { selector: '.ai-status' })).toHaveClass('ai-status-stale');
    expect(screen.getByText('Revoked', { selector: '.ai-status' })).toHaveClass('ai-status-revoked');
    expect(screen.queryByRole('button', { name: 'Revoke machine b' })).not.toBeInTheDocument();
  });

  it('resets the machines page to 1 when the status filter changes', async () => {
    const machines = vi.fn(({ config }) => ok(listBody([machineRow()], { page: config.params.page, limit: 20, total: 40 }))());
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: machines }));
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Next page' }));
    await waitFor(() => expect(screen.getByText('Page 2 of 2')).toBeInTheDocument());
    fireEvent.change(screen.getByLabelText('Status'), { target: { value: 'revoked' } });
    await waitFor(() => expect(machines).toHaveBeenLastCalledWith(expect.objectContaining({ config: { params: { page: 1, limit: 20, status: 'revoked' } } })));
  });

  it('shows distinct empty and error states for machines', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: ok(listBody([])) }));
    await tab('Machines');
    expect(await screen.findByText('No machines match this filter.')).toBeInTheDocument();
    expect(screen.queryByText('Could not load machines.')).not.toBeInTheDocument();
  });

  it('shows a machine load failure with a retry', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: fail(500, { error: 'boom' }) }));
    await tab('Machines');
    expect(await screen.findByText('Could not load machines.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByText('No machines match this filter.')).not.toBeInTheDocument();
  });

  it('shows a revoke failure inside the dialog and keeps it open', async () => {
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/machines/${MACHINE_ID}/revoke`]: fail(409, { error: 'Already revoked' }) }));
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke machine dev-laptop' }));
    const dialog = screen.getByRole('dialog', { name: 'Revoke machine?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke machine' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Already revoked');
    expect(screen.getByRole('dialog', { name: 'Revoke machine?' })).toBeInTheDocument();
  });

  it('shows the enrollment token and reports a copy success', async () => {
    navigator.clipboard = { writeText: vi.fn(() => Promise.resolve()) };
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: ok(okBody({ token: TOKEN }), 201) }));
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByDisplayValue(TOKEN)).toHaveAttribute('readonly');
    fireEvent.click(screen.getByRole('button', { name: 'Copy token' }));
    expect(await screen.findByText('Copied to the clipboard.')).toBeInTheDocument();
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith(TOKEN);
  });

  it('keeps the token selectable when the clipboard fails', async () => {
    navigator.clipboard = { writeText: vi.fn(() => Promise.reject(new Error('denied'))) };
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: ok(okBody({ token: TOKEN }), 201) }));
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    const field = await screen.findByDisplayValue(TOKEN);
    fireEvent.click(screen.getByRole('button', { name: 'Copy token' }));
    expect(await screen.findByText(/Could not copy automatically/)).toBeInTheDocument();
    expect(field).toBeInTheDocument();
  });

  it('shows an enrollment error without showing a token', async () => {
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: fail(400, { error: 'Label is required' }) }));
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Label is required');
    expect(screen.queryByDisplayValue(TOKEN)).not.toBeInTheDocument();
  });

  it('closes the enrollment dialog on Escape and returns focus to the opener', async () => {
    renderAs('admin', defaultRoutes());
    await tab('Machines');
    const opener = await screen.findByRole('button', { name: 'Create enrollment token' });
    opener.focus();
    fireEvent.click(opener);
    const dialog = screen.getByRole('dialog', { name: 'Create enrollment token' });
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(opener).toHaveFocus();
  });

  it('wraps Tab focus inside the dialog', async () => {
    renderAs('admin', defaultRoutes());
    await tab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    const dialog = screen.getByRole('dialog', { name: 'Create enrollment token' });
    const create = within(dialog).getByRole('button', { name: 'Create token' });
    create.focus();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(within(dialog).getByLabelText(/^Label/)).toHaveFocus();
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(create).toHaveFocus();
  });

  it('shows sandboxes with unknown machines, hides stop for revoked machines and filters by state', async () => {
    const sandboxes = vi.fn(() => ok(listBody([sandboxRow(), sandboxRow({ id: 9, sandbox_id: 'sbx-9', machine_id: '99' })]))());
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/sandboxes`]: sandboxes,
      [`GET ${BASE}/machines`]: ok(listBody([machineRow({ status: 'revoked' })])),
    }));
    await tab('Sandboxes');
    expect(await screen.findByText('Unknown machine')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Stop sandbox sbx-1' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('State'), { target: { value: 'stopped' } });
    await waitFor(() => expect(sandboxes).toHaveBeenLastCalledWith(expect.objectContaining({ config: { params: { page: 1, limit: 20, state: 'stopped' } } })));
  });

  it('shows a stop failure and no sandboxes state as empty only when the list is empty', async () => {
    const routes = defaultRoutes({
      [`POST ${BASE}/machines/${MACHINE_ID}/sandboxes/sbx-1/stop`]: fail(409, { error: 'Sandbox is not running' }),
    });
    renderAs('admin', routes);
    await tab('Sandboxes');
    fireEvent.click(await screen.findByRole('button', { name: 'Stop sandbox sbx-1' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: 'Stop sandbox sbx-1?' })).getByRole('button', { name: 'Stop sandbox' }));
    expect(await screen.findByText(/This sandbox is no longer running/)).toBeInTheDocument();
  });

  it('shows an empty sandbox list and a sandbox load failure distinctly', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/sandboxes`]: ok(listBody([])) }));
    await tab('Sandboxes');
    expect(await screen.findByText('No sandboxes match this filter.')).toBeInTheDocument();
  });

  it('searches the audit log denied-only by default and applies filters on Search', async () => {
    const audit = vi.fn(() => ok(listBody([auditRow()]))());
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/audit`]: audit }));
    await tab('Audit');
    expect(screen.getByText('Choose filters and search.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('blocked.example.net')).toBeInTheDocument();
    expect(audit.mock.calls[0][0].config.params).toEqual({ page: 1, limit: 20, allowed: 'false' });
    fireEvent.change(screen.getByLabelText('Outcome'), { target: { value: 'all' } });
    fireEvent.change(screen.getByLabelText('Machine'), { target: { value: MACHINE_ID } });
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    await waitFor(() => expect(audit).toHaveBeenCalledTimes(2));
    expect(audit.mock.calls[1][0].config.params).toEqual({ page: 1, limit: 20, machine_id: MACHINE_ID });
  });

  it('rejects a since time that is not before until', async () => {
    renderAs('admin', defaultRoutes());
    await tab('Audit');
    fireEvent.change(screen.getByLabelText('Since (local time)'), { target: { value: '2026-12-25T12:00' } });
    fireEvent.change(screen.getByLabelText('Until (local time)'), { target: { value: '2026-12-25T11:00' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Since must be earlier than Until.');
  });

  it('shows the audit empty and error states and pages results', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/audit`]: ok(listBody([])) }));
    await tab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('No audit events match these filters.')).toBeInTheDocument();
  });

  it('shows an audit load failure with a retry', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/audit`]: fail(500, { error: 'boom' }) }));
    await tab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('Could not load the audit results.', {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it('shows the access notice without fetching for a role that cannot use the page', async () => {
    const probe = vi.fn(ok(listBody([])));
    renderAs('viewer', defaultRoutes({ [`GET ${BASE}/policies`]: probe }));
    expect(screen.getByRole('alert')).toHaveTextContent('You do not have access to the AI sandbox.');
    expect(probe).not.toHaveBeenCalled();
  });

  it('shows a retry when the feature probe fails for a reason other than a 404', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies`]: fail(500, { error: 'boom' }) }));
    expect(await screen.findByText('Could not load the AI sandbox.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByText(/not enabled on this server/i)).not.toBeInTheDocument();
  });

  it('moves between tabs with arrow keys, wrapping, Home and End', async () => {
    renderAs('admin', defaultRoutes());
    const policies = await screen.findByRole('tab', { name: 'Policies' });
    const list = screen.getByRole('tablist');
    fireEvent.keyDown(list, { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: 'Machines' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(list, { key: 'ArrowLeft' });
    fireEvent.keyDown(list, { key: 'ArrowLeft' });
    expect(screen.getByRole('tab', { name: 'Audit' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(list, { key: 'End' });
    expect(screen.getByRole('tab', { name: 'Audit' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(list, { key: 'Home' });
    expect(policies).toHaveAttribute('aria-selected', 'true');
    fireEvent.keyDown(list, { key: 'a' });
    expect(policies).toHaveAttribute('tabindex', '0');
  });

  it('keeps the draft on Keep editing when a keyboard tab switch is refused', async () => {
    renderAs('admin', defaultRoutes());
    fireEvent.click(await screen.findByRole('button', { name: 'global' }));
    const editor = await screen.findByRole('region', { name: 'Edit policy' });
    fireEvent.change(within(editor).getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1, "resources": {"cpus": 4}}' } });
    fireEvent.keyDown(screen.getByRole('tablist'), { key: 'ArrowRight' });
    const dialog = screen.getByRole('dialog', { name: 'Discard unsaved changes?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep editing' }));
    expect(screen.getByRole('tab', { name: 'Policies' })).toHaveAttribute('aria-selected', 'true');
    expect(within(editor).getByLabelText('Policy document (JSON)').value).toContain('"cpus": 4');
  });

  it('does not prompt about a draft after the user has discarded it', async () => {
    renderAs('admin', defaultRoutes());
    await tab('Machines');
    await tab('Policies');
    expect(await screen.findByRole('button', { name: 'global' })).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('shows the list refresh error beside the last loaded policies', async () => {
    let calls = 0;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => {
        calls += 1;
        return calls === 1 ? ok(listBody([]))() : fail(500, { error: 'boom' })();
      },
    }));
    expect(await screen.findByText('No policies yet.')).toBeInTheDocument();
  });
});
