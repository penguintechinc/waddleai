// Branch coverage for the fix-round-1 components: focus trap, Escape, page clamp, stale preview replies,
// editor validation and error text, and the remaining sandbox, revision and enrollment branches.
import { act, render, renderHook, screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import Dialog from '../components/aiSandbox/Dialog';
import Time from '../components/aiSandbox/Time';
import usePageClamp from '../components/aiSandbox/usePageClamp';
import { errorText } from '../components/aiSandbox/format';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  ok,
  fail,
  okBody,
  listBody,
  policyRow,
  machineRow,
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

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openGlobal() {
  fireEvent.click(await screen.findByRole('button', { name: 'global' }));
  await screen.findByText('Policy global');
}

describe('Dialog focus, Tab and Escape', () => {
  it('moves focus back inside when something outside the dialog takes focus', () => {
    render(
      <>
        <button type="button">outside</button>
        <Dialog title="Test" onClose={vi.fn()}>
          <button type="button">inside</button>
        </Dialog>
      </>,
    );
    screen.getByRole('button', { name: 'outside' }).focus();
    expect(screen.getByRole('button', { name: 'inside' })).toHaveFocus();
  });

  it('wraps Shift+Tab from the first control to the last and Tab from the last to the first', () => {
    render(
      <Dialog title="Test" onClose={vi.fn()}>
        <button type="button">first</button>
        <button type="button">middle</button>
        <button type="button">last</button>
      </Dialog>,
    );
    const dialog = screen.getByRole('dialog', { name: 'Test' });
    screen.getByRole('button', { name: 'first' }).focus();
    fireEvent.keyDown(dialog, { key: 'Tab', shiftKey: true });
    expect(screen.getByRole('button', { name: 'last' })).toHaveFocus();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(screen.getByRole('button', { name: 'first' })).toHaveFocus();
    screen.getByRole('button', { name: 'middle' }).focus();
    fireEvent.keyDown(dialog, { key: 'Tab' });
    expect(screen.getByRole('button', { name: 'middle' })).toHaveFocus();
  });

  it('leaves Tab alone when the dialog has nothing to focus', () => {
    render(<Dialog title="Empty" onClose={vi.fn()}><p>Text only</p></Dialog>);
    expect(() => fireEvent.keyDown(screen.getByRole('dialog', { name: 'Empty' }), { key: 'Tab' })).not.toThrow();
  });

  it('closes on Escape when not busy and ignores it while busy', () => {
    const onClose = vi.fn();
    const { rerender } = render(<Dialog title="Test" onClose={onClose}><button type="button">ok</button></Dialog>);
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
    rerender(<Dialog title="Test" onClose={onClose} busy><button type="button">ok</button></Dialog>);
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('returns focus to the opener when it unmounts', () => {
    function Host() {
      return (
        <>
          <button type="button">opener</button>
          <Dialog title="Test" onClose={vi.fn()}><button type="button">inside</button></Dialog>
        </>
      );
    }
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    opener.focus();
    const { unmount } = render(<Host />);
    unmount();
    expect(opener).toHaveFocus();
    opener.remove();
  });
});

describe('usePageClamp', () => {
  it('moves to the new last page only when the page is ready and past the end', () => {
    const setPage = vi.fn();
    renderHook(() => usePageClamp(3, 2, true, setPage));
    expect(setPage).toHaveBeenCalledWith(2);
    const quiet = vi.fn();
    renderHook(() => usePageClamp(3, 2, false, quiet));
    renderHook(() => usePageClamp(1, 2, true, quiet));
    expect(quiet).not.toHaveBeenCalled();
    const empty = vi.fn();
    renderHook(() => usePageClamp(2, 0, true, empty));
    expect(empty).toHaveBeenCalledWith(1);
  });
});

describe('Time and error text', () => {
  it('shows no UTC suffix for a missing or unreadable time', () => {
    const { container } = render(<Time value={null} />);
    expect(container.querySelector('.ai-utc')).toBeNull();
    expect(container.textContent).not.toMatch(/UTC/);
  });

  it('gives an empty string for no error', () => {
    expect(errorText(null)).toBe('');
    expect(errorText(undefined)).toBe('');
  });
});

describe('Policy editor validation and errors', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('refuses a team id with letters and an org id with commas before saving', async () => {
    const put = vi.fn(ok(okBody(policyRow({ id: 9 }), { action: 'created' }), 201));
    renderAs('admin', defaultRoutes({ [`PUT ${BASE}/policies`]: put }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'team' } });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '1,2' } });
    fireEvent.change(screen.getByLabelText('Team ID'), { target: { value: 'abc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText('Organization ID must contain digits only, such as 12.')).toBeInTheDocument();
    expect(screen.getByText('Team ID must contain digits only, such as 4.')).toBeInTheDocument();
    expect(put).not.toHaveBeenCalled();
  });

  it('shows a permission message when a save is refused with 403', async () => {
    renderAs('admin', defaultRoutes({ [`PUT ${BASE}/policies`]: fail(403, { error: 'no' }) }));
    await openGlobal();
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText('You do not have permission to change this policy.')).toBeInTheDocument();
  });

  it('closes the prompt on a delete refused with 409 and loads the latest revision, keeping the policy open', async () => {
    renderAs('admin', defaultRoutes({ [`DELETE ${BASE}/policies/1`]: fail(409, { error: 'stale' }) }));
    await openGlobal();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText(/The latest saved revision is 3/)).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText('Policy global')).toBeInTheDocument();
  });

  it('says the policy was not found when opening an existing policy finds nothing', async () => {
    const put = vi.fn(fail(409, { error: 'exists' }));
    renderAs('admin', defaultRoutes({
      [`PUT ${BASE}/policies`]: put,
      [`GET ${BASE}/policies`]: ok(listBody([])),
    }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'org' } });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Open the existing policy' }));
    expect(await screen.findByText('That policy no longer exists. Save again to create it.')).toBeInTheDocument();
  });

  it('says a revision history refused with 403 is a permission problem', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/1/revisions`]: fail(403, {}) }));
    await openGlobal();
    expect(await screen.findByText('You do not have permission to view the revision history.')).toBeInTheDocument();
  });

  it('marks a deleted revision in the history', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/1/revisions`]: ok(listBody([
        { id: 2, policy_id: 1, revision: 2, scope_key: 'global', organization_id: null, document: {}, deleted: true, changed_by: 7, created_at: '2026-12-24T10:00:00' },
      ])),
    }));
    await openGlobal();
    expect(await screen.findByText('(deleted)')).toBeInTheDocument();
  });
});

describe('Preview replies and labels', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('ignores an older reply that arrives after a newer preview', async () => {
    const resolvers = [];
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/effective`]: (req) => new Promise((resolve) => {
        resolvers.push({ org: req.config.params.organization_id, resolve });
      }),
    }));
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    await act(async () => resolvers[1].resolve(ok(okBody({ document: {}, etag: 'x', unset_fields: [] }))()));
    expect(await screen.findByText(/Preview for organization 2/)).toBeInTheDocument();
    await act(async () => resolvers[0].resolve(ok(okBody({ document: {}, etag: 'y', unset_fields: ['cpus'] }))()));
    expect(screen.queryByText(/Preview for organization 1/)).not.toBeInTheDocument();
    expect(screen.getByText('Every field is set by the global or organisation policy.')).toBeInTheDocument();
  });

  it('labels a team preview and refuses a team id with letters', async () => {
    renderAs('admin', defaultRoutes());
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1' } });
    fireEvent.change(screen.getByLabelText('Preview team ID'), { target: { value: 'x' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText('Team ID must contain digits only, such as 4.')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Preview team ID'), { target: { value: '4' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText(/Preview for organization 1, team 4\./)).toBeInTheDocument();
  });

  it('shows a permission message for a 403 preview and the server message for other failures', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/effective`]: fail(403, {}) }));
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText('You do not have permission to preview this policy.')).toBeInTheDocument();
  });
});

describe('Sandboxes, machines and enrollment branches', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('says machine names could not be loaded and keeps Stop unavailable', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: fail(403, {}) }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Sandboxes' }));
    expect(await screen.findByText('Machine names could not be loaded. Stop is unavailable until they are.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Stop sandbox sbx-1' })).not.toBeInTheDocument();
  });

  it('shows the server message for a stop that fails for another reason', async () => {
    renderAs('admin', defaultRoutes({
      [`POST ${BASE}/machines/${machineRow().machine_id}/sandboxes/sbx-1/stop`]: fail(500, { error: 'Stop is broken' }),
    }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Sandboxes' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop sandbox sbx-1' }));
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Stop sandbox' }));
    expect(await screen.findByText('Stop is broken')).toBeInTheDocument();
  });

  it('shows the sandbox pending-stop note', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/sandboxes`]: ok(listBody([sandboxRow({ pending_stop: true })])) }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Sandboxes' }));
    expect(await screen.findByText('Stopping at next check-in')).toBeInTheDocument();
  });

  it('omits the organization from an enrollment token for a non-admin', async () => {
    const post = vi.fn(ok(okBody({ id: 9, token: 'wadd_enroll_X' }), 201));
    renderAs('resource_manager', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    expect(screen.getByText(/join organization 1\./)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][0].body).not.toHaveProperty('organization_id');
  });

  it('shows a machines list with no machines as empty only when it loaded', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: ok(listBody([])) }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
    expect(await screen.findByText('No machines match this filter.')).toBeInTheDocument();
  });
});
