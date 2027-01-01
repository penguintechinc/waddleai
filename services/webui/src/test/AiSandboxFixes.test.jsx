// Fix round 1 for the AI sandbox page: one test per review finding, plus the surviving-mutation checks.
import { act, render, screen, waitFor, fireEvent, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import MachinesTab from '../components/aiSandbox/MachinesTab';
import { appliedLabel } from '../components/aiSandbox/appliedLabel';
import Pager from '../components/aiSandbox/Pager';
import { isId, errorText } from '../components/aiSandbox/format';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  TOKEN,
  MACHINE_ID_2,
  ok,
  fail,
  okBody,
  listBody,
  policyRow,
  machineRow,
  sandboxRow,
  httpError,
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
const POLICIES = `GET ${BASE}/policies`;
// Background refetches retry server errors (about 3 s in total), so these waits are longer than the default.
const SLOW = 15000;

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openGlobalPolicy() {
  fireEvent.click(await screen.findByRole('button', { name: 'global' }));
  await screen.findByText('Policy global');
  return screen.getByLabelText('Policy document (JSON)');
}

async function openTab(name) {
  fireEvent.click(await screen.findByRole('tab', { name }));
}

describe('C1: a failed background refresh keeps the draft and the token', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('keeps an unsaved policy draft when a background refetch fails', async () => {
    let failing = false;
    const { client } = renderAs('admin', defaultRoutes({
      [POLICIES]: () => (failing ? fail(500, { error: 'boom' })() : ok(listBody([policyRow()]))()),
    }));
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "marker": "keep-me"}' } });
    failing = true;
    await act(() => client.invalidateQueries({ queryKey: ['ai-sandbox'] }));
    expect(await screen.findByText(/Could not refresh policies/, {}, { timeout: SLOW })).toBeInTheDocument();
    expect(screen.getByLabelText('Policy document (JSON)')).toHaveValue('{"version": 1, "marker": "keep-me"}');
    expect(screen.getByText('Policy global')).toBeInTheDocument();
  }, SLOW + 5000);

  it('keeps the enrollment token on screen when a background machines refetch fails', async () => {
    let failing = false;
    const { client } = renderAs('admin', defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: ok(okBody({ id: 9, token: TOKEN }), 201),
      [`GET ${BASE}/machines`]: () => (failing ? fail(500, { error: 'boom' })() : ok(listBody([machineRow()]))()),
    }));
    await openTab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByDisplayValue(TOKEN)).toBeInTheDocument();
    failing = true;
    await act(() => client.invalidateQueries({ queryKey: ['ai-sandbox', 'machines'] }));
    expect(await screen.findByText(/Could not refresh machines/, {}, { timeout: SLOW })).toBeInTheDocument();
    expect(screen.getByDisplayValue(TOKEN)).toBeInTheDocument();
  }, SLOW + 5000);

  it('recovers a policy list that failed with no data to show', async () => {
    let calls = 0;
    renderAs('admin', defaultRoutes({
      [POLICIES]: () => {
        calls += 1;
        return calls === 1 ? fail(500, { error: 'boom' })() : ok(listBody([policyRow()]))();
      },
    }));
    expect(await screen.findByRole('button', { name: 'global' }, { timeout: SLOW })).toBeInTheDocument();
    expect(calls).toBeGreaterThanOrEqual(2);
  }, SLOW + 5000);
});

describe('C2: New policy over an existing scope', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('says the policy exists, keeps the draft, and opens the existing policy on request', async () => {
    const put = vi.fn(fail(409, { error: 'revision conflict' }));
    renderAs('admin', defaultRoutes({
      [PUT]: put,
      [POLICIES]: ok(listBody([policyRow({ id: 2, scope_type: 'org', scope_key: 'org:2', organization_id: 2 })])),
    }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'org' } });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText(/A policy for org:2 already exists/)).toBeInTheDocument();
    expect(put.mock.calls[0][0].body).toEqual(expect.objectContaining({ expected_revision: 0 }));
    expect(screen.getByLabelText('Organization ID')).toHaveValue('2');
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    expect(await screen.findByText('Policy org:2')).toBeInTheDocument();
  });
});

describe('I2 and I4: guard and slow save', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('keeps the unsaved-draft guard armed when the selected scope is clicked again', async () => {
    renderAs('admin', defaultRoutes());
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "edited": true}' } });
    fireEvent.click(screen.getByRole('button', { name: 'global' }));
    fireEvent.click(screen.getByRole('button', { name: 'New policy' }));
    expect(await screen.findByRole('dialog', { name: 'Discard unsaved changes?' })).toBeInTheDocument();
    expect(screen.getByLabelText('Policy document (JSON)')).toHaveValue('{"version": 1, "edited": true}');
  });

  it('does not pull the user back to the old scope when a slow save finishes', async () => {
    let resolveSave;
    renderAs('admin', defaultRoutes({
      [PUT]: () => new Promise((resolve) => {
        resolveSave = () => resolve({ status: 200, data: okBody(policyRow({ revision: 4 }), { action: 'updated' }) });
      }),
    }));
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "slow": true}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    fireEvent.click(screen.getByRole('button', { name: 'New policy' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Discard changes' }));
    expect(await screen.findByRole('heading', { name: 'New policy' })).toBeInTheDocument();
    await act(async () => resolveSave());
    await waitFor(() => expect(screen.getByRole('heading', { name: 'New policy' })).toBeInTheDocument());
    expect(screen.queryByText('Policy global')).not.toBeInTheDocument();
  });
});

describe('I7: conflicts, failed reloads and deletion meanwhile', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('offers Try again when the reload after a conflict fails, and keeps the draft', async () => {
    let reloadFails = false;
    renderAs('admin', defaultRoutes({
      [PUT]: fail(409, { error: 'stale' }),
      [POLICIES]: () => (reloadFails ? fail(500, { error: 'boom' })() : ok(listBody([policyRow()]))()),
    }));
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "mine": true}' } });
    reloadFails = true;
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    const alert = await screen.findByText(/Could not load the latest revision/);
    expect(alert).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(screen.getByLabelText('Policy document (JSON)')).toHaveValue('{"version": 1, "mine": true}');
  });

  it('says a policy deleted meanwhile is gone and offers to recreate it from the draft with expected_revision 0', async () => {
    const put = vi.fn(fail(409, { error: 'stale' }));
    let deleted = false;
    renderAs('admin', defaultRoutes({
      [PUT]: put,
      [POLICIES]: () => (deleted ? ok(listBody([]))() : ok(listBody([policyRow()]))()),
    }));
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "again": true}' } });
    deleted = true;
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText(/This policy was deleted while you were editing/)).toBeInTheDocument();
    put.mockImplementation(ok(okBody(policyRow({ id: 5, revision: 1 }), { action: 'created' }), 201));
    fireEvent.click(screen.getByRole('button', { name: 'Recreate the policy from my draft' }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2));
    expect(put.mock.calls[1][0].body).toEqual(expect.objectContaining({ expected_revision: 0, document: { version: 1, again: true } }));
  });
});

describe('I3 and M1: revision use and delete', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('asks before replacing a dirty draft with a historical version', async () => {
    renderAs('admin', defaultRoutes());
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "dirty": true}' } });
    fireEvent.click(await screen.findByRole('button', { name: 'Use this version' }));
    expect(await screen.findByRole('dialog', { name: 'Replace your draft?' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Keep my draft' }));
    expect(screen.getByLabelText('Policy document (JSON)')).toHaveValue('{"version": 1, "dirty": true}');
  });

  it('sends the revision it deletes from and warns when a dirty draft will be lost', async () => {
    const del = vi.fn(ok(okBody({ id: 1 }), 200));
    renderAs('admin', defaultRoutes({ [`DELETE ${BASE}/policies/1`]: del }));
    const doc = await openGlobalPolicy();
    fireEvent.change(doc, { target: { value: '{"version": 1, "gone": true}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Your unsaved draft will be lost too.')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(del).toHaveBeenCalledTimes(1));
    expect(del.mock.calls[0][0].config).toEqual({ params: { expected_revision: 3 } });
  });
});

describe('I6: a 403 gives a permission message without a retry', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('does not offer Try again for a forbidden machines list', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: fail(403, { error: 'no' }) }));
    await openTab('Machines');
    expect(await screen.findByText('You do not have permission to view machines.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument();
  });
});

describe('I8, I10 and M2: enrollment dialog focus, label and busy state', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    window.confirm = vi.fn(() => true);
  });

  it('marks the label required, refuses an empty label locally, and focuses the token once it appears', async () => {
    const post = vi.fn(ok(okBody({ id: 9, token: TOKEN }), 201));
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    await openTab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    expect(screen.getByText('Label (required)')).toBeInTheDocument();
    // Whitespace passes the browser's required check, so the component's own check is what refuses it.
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: '   ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByText('Enter a label for this token.')).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    const field = await screen.findByDisplayValue(TOKEN);
    expect(field).toHaveFocus();
  });

  it('says which organisation the token joins', async () => {
    renderAs('admin', defaultRoutes());
    await openTab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    expect(screen.getByText(/join organization 1\./)).toBeInTheDocument();
  });

  it('ignores Escape while a token request is running', async () => {
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: () => new Promise(() => {}) }));
    await openTab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Create token' })).toBeDisabled());
    fireEvent.keyDown(screen.getByRole('dialog', { name: 'Create enrollment token' }), { key: 'Escape' });
    expect(screen.getByRole('dialog', { name: 'Create enrollment token' })).toBeInTheDocument();
  });

  it('never prints the enrollment token to the console', async () => {
    const spies = ['log', 'info', 'warn', 'error', 'debug'].map((name) => vi.spyOn(console, name));
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: ok(okBody({ id: 9, token: TOKEN }), 201) }));
    await openTab('Machines');
    fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
    fireEvent.change(screen.getByLabelText(/^Label/), { target: { value: 'laptop' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    await screen.findByDisplayValue(TOKEN);
    const printed = spies.flatMap((spy) => spy.mock.calls).map((args) => args.map(String).join(' '));
    expect(printed.some((line) => line.includes(TOKEN))).toBe(false);
    spies.forEach((spy) => spy.mockRestore());
  });
});

describe('Surviving mutations: failed refresh must not empty the lists', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps machine rows visible after a failed refresh and does not show the empty state', async () => {
    let failing = false;
    const { client } = renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: () => (failing ? fail(500, { error: 'boom' })() : ok(listBody([machineRow()]))()),
    }));
    await openTab('Machines');
    expect(await screen.findByText('dev-laptop')).toBeInTheDocument();
    failing = true;
    await act(() => client.invalidateQueries({ queryKey: ['ai-sandbox', 'machines'] }));
    expect(await screen.findByText(/Could not refresh machines/, {}, { timeout: SLOW })).toBeInTheDocument();
    expect(screen.getByText('dev-laptop')).toBeInTheDocument();
    expect(screen.queryByText('No machines match this filter.')).not.toBeInTheDocument();
  }, SLOW + 5000);

  it('keeps sandbox rows visible after a failed refresh and does not show the empty state', async () => {
    let failing = false;
    const { client } = renderAs('admin', defaultRoutes({
      [`GET ${BASE}/sandboxes`]: () => (failing ? fail(500, { error: 'boom' })() : ok(listBody([sandboxRow()]))()),
    }));
    await openTab('Sandboxes');
    expect(await screen.findByText('sbx-1')).toBeInTheDocument();
    failing = true;
    await act(() => client.invalidateQueries({ queryKey: ['ai-sandbox', 'sandboxes'] }));
    expect(await screen.findByText(/Could not refresh sandboxes/, {}, { timeout: SLOW })).toBeInTheDocument();
    expect(screen.getByText('sbx-1')).toBeInTheDocument();
    expect(screen.queryByText('No sandboxes match this filter.')).not.toBeInTheDocument();
  }, SLOW + 5000);
});

describe('Machine applied state, last error, UTC and stop rules', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('maps policy_current to Applied, Not current and Unknown, and never uses applied_etag', () => {
    expect(appliedLabel(true)).toBe('Applied');
    expect(appliedLabel(false)).toBe('Not current');
    expect(appliedLabel(null)).toBe('Unknown');
    expect(appliedLabel(undefined)).toBe('Unknown');
  });

  it('shows the machine applied state, last error text and the UTC time', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: ok(listBody([
        machineRow({ name: 'stale-box', policy_current: null, applied_etag: 'sha256:abc', last_error: 'policy rejected: bad host' }),
      ])),
    }));
    await openTab('Machines');
    expect(await screen.findByText('Unknown')).toBeInTheDocument();
    expect(screen.getByText('policy rejected: bad host')).toBeInTheDocument();
    expect(screen.getAllByText(/UTC\)/).length).toBeGreaterThan(0);
  });

  it('hides Stop for a sandbox whose machine status is unknown', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: ok(listBody([machineRow({ status: null })])),
    }));
    await openTab('Sandboxes');
    await screen.findByText('sbx-1');
    expect(screen.queryByRole('button', { name: 'Stop sandbox sbx-1' })).not.toBeInTheDocument();
  });

  it('gives a 403 on the machines table the permission message', async () => {
    useAuth.mockReturnValue({ user: userFor('admin') });
    installAxios(axios, defaultRoutes({ [`GET ${BASE}/machines`]: fail(403, {}) }));
    renderWithClient(<MachinesTab organizationId={1} />);
    expect(await screen.findByText('You do not have permission to view machines.')).toBeInTheDocument();
  });
});

describe('Audit by machine name', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('lists every machine page by name and shows Machine and Sandbox columns', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: (req) => {
        const page = req.config?.params?.page ?? 1;
        return page === 1
          ? ok(listBody([machineRow()], { page: 1, limit: 1, total: 2 }))()
          : ok(listBody([machineRow({ machine_id: MACHINE_ID_2, name: 'build-box' })], { page: 2, limit: 1, total: 2 }))();
      },
    }));
    await openTab('Audit');
    expect(await screen.findByRole('option', { name: 'dev-laptop' })).toBeInTheDocument();
    expect(await screen.findByRole('option', { name: 'build-box' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByRole('columnheader', { name: 'Machine' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Sandbox' })).toBeInTheDocument();
    expect(await screen.findByText('blocked.example.net')).toBeInTheDocument();
  });

  it('shows the field named by a 400 on the audit search', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/audit`]: fail(400, { error: 'since is not a valid time', field: 'since' }) }));
    await openTab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText(/since is not a valid time/)).toBeInTheDocument();
    expect(screen.getByText(/Field: since/)).toBeInTheDocument();
  });
});

describe('Preview: ids, staleness and labels', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('refuses an organization id with commas or letters locally and sends no request', async () => {
    const effective = vi.fn(ok(okBody({ document: {}, etag: 'x', unset_fields: [] })));
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/effective`]: effective }));
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1,200' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText(/Organization ID must contain digits only/)).toBeInTheDocument();
    expect(effective).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '12abc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(effective).not.toHaveBeenCalled();
  });

  it('labels the result with the organization and clears it when an input changes', async () => {
    renderAs('admin', defaultRoutes());
    await screen.findByRole('button', { name: 'global' });
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText(/Preview for organization 1/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Preview organization ID'), { target: { value: '2' } });
    expect(screen.queryByText(/Preview for organization 1/)).not.toBeInTheDocument();
  });
});

describe('Shared helpers and pager', () => {
  it('accepts plain digits only as ids', () => {
    expect(isId('12')).toBe(true);
    expect(isId(' 12 ')).toBe(true);
    expect(isId('1,200')).toBe(false);
    expect(isId('12abc')).toBe(false);
    expect(isId('')).toBe(false);
  });

  it('adds the offending field to an API error', () => {
    expect(errorText(httpError(400, {}).response ? { message: 'bad', field: 'since' } : {})).toBe('bad Field: since');
    expect(errorText({ message: 'plain' })).toBe('plain');
  });

  it('moves between pages and stops at the ends', () => {
    const onChange = vi.fn();
    const { rerender } = render(<Pager page={1} pages={2} onChange={onChange} />);
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Next page' }));
    expect(onChange).toHaveBeenCalledWith(2);
    rerender(<Pager page={2} pages={2} onChange={onChange} />);
    expect(screen.getByRole('button', { name: 'Next page' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Previous page' }));
    expect(onChange).toHaveBeenLastCalledWith(1);
  });

  it('disables both pager buttons while disabled', () => {
    render(<Pager page={2} pages={3} onChange={vi.fn()} disabled />);
    expect(screen.getByRole('button', { name: 'Previous page' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Next page' })).toBeDisabled();
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});
