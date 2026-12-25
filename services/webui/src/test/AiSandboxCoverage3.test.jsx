// Remaining branches for the fix-round-1 surfaces: audit search and paging, retry buttons on every
// failed read, revision rows without a document, and the dialog focus fallbacks.
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import Dialog from '../components/aiSandbox/Dialog';
import EnrollmentDialog from '../components/aiSandbox/EnrollmentDialog';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  ok,
  fail,
  listBody,
  policyRow,
  auditRow,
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

const UNKNOWN_MACHINE = '00000000-0000-4000-8000-000000000000';
const never = () => new Promise(() => {});

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openTab(name) {
  fireEvent.click(await screen.findByRole('tab', { name }));
}

async function openGlobal() {
  fireEvent.click(await screen.findByRole('button', { name: 'global' }));
  await screen.findByText('Policy global');
}

const auditCalls = () => axios.get.mock.calls.filter(([url]) => url === `${BASE}/audit`).length;
const callsTo = (url) => axios.get.mock.calls.filter(([u]) => u === url).length;

describe('Audit search, rows, and retry', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps the results and does not refetch when Search is pressed again with the same filters', async () => {
    renderAs('admin', defaultRoutes());
    await openTab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('blocked.example.net')).toBeInTheDocument();
    const before = auditCalls();
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    await new Promise((r) => setTimeout(r, 20));
    expect(auditCalls()).toBe(before);
    expect(screen.getByText('blocked.example.net')).toBeInTheDocument();
  });

  it('says machine names could not be loaded and still lets the audit search run', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/machines`]: fail(403) }));
    await openTab('Audit');
    expect(await screen.findByText('Machine names could not be loaded.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('blocked.example.net')).toBeInTheDocument();
  });

  it('offers Try again when the audit search fails, and runs it again', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/audit`]: fail(404, { error: 'gone' }) }));
    await openTab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('Could not load the audit results.')).toBeInTheDocument();
    const before = auditCalls();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(auditCalls()).toBeGreaterThan(before));
  });

  it('shows Allowed and Denied rows, and a machine name or Unknown machine', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/audit`]: ok(listBody([
        auditRow(),
        auditRow({ id: 12, allowed: true, host: 'ok.example.net', machine_id: UNKNOWN_MACHINE, sandbox_id: 'sbx-9' }),
      ])),
    }));
    await openTab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    expect(await screen.findByText('ok.example.net')).toBeInTheDocument();
    const table = screen.getByRole('table').textContent;
    expect(table).toContain('Allowed');
    expect(table).toContain('Denied');
    expect(table).toContain('Unknown machine');
  });

  it('shows the pager when the audit has more than one page and moves to page 2', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/audit`]: (req) => ok(listBody([auditRow()], { page: req.config?.params?.page ?? 1, limit: 1, total: 2 }))(),
    }));
    await openTab('Audit');
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Next page' }));
    await waitFor(() => expect(axios.get.mock.calls.some(([u, c]) => u === `${BASE}/audit` && c?.params?.page === 2)).toBe(true));
  });
});

describe('Retry and pending states on the policy surfaces', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('offers Try again on a failed policy refresh and on a failed page probe refresh', async () => {
    let failing = false;
    const client = renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => (failing
        ? fail(400, { error: 'bad' })()
        : ok(listBody([policyRow()]))()),
    })).client;
    await openTab('Policies');
    await screen.findByRole('button', { name: 'global' });
    failing = true;
    await client.invalidateQueries({ queryKey: ['ai-sandbox'] });
    await screen.findAllByText(/Could not refresh/);
    const retries = screen.getAllByRole('button', { name: 'Try again' });
    const before = callsTo(`${BASE}/policies`);
    retries.forEach((b) => fireEvent.click(b));
    await waitFor(() => expect(callsTo(`${BASE}/policies`)).toBeGreaterThan(before));
  });

  it('offers Try again on a page that has no data yet, and runs the probe again', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies`]: fail(400, { error: 'bad' }) }));
    expect(await screen.findByText('Could not load the AI sandbox.')).toBeInTheDocument();
    const before = callsTo(`${BASE}/policies`);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(callsTo(`${BASE}/policies`)).toBeGreaterThan(before));
  });

  it('pages the policy list and moves to page 2', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: (req) => ok(listBody([policyRow()], { page: req.config?.params?.page ?? 1, limit: 1, total: 2 }))(),
    }));
    await openTab('Policies');
    fireEvent.click(await screen.findByRole('button', { name: 'Next page' }));
    await waitFor(() => expect(axios.get.mock.calls.some(([u, c]) => u === `${BASE}/policies` && c?.params?.page === 2)).toBe(true));
  });

  it('says the revision history could not load and offers Try again', async () => {
    renderAs('admin', defaultRoutes({ [`GET ${BASE}/policies/1/revisions`]: fail(400, { error: 'bad' }) }));
    await openTab('Policies');
    await openGlobal();
    expect(await screen.findByText('Could not load the revision history.')).toBeInTheDocument();
    const before = callsTo(`${BASE}/policies/1/revisions`);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(callsTo(`${BASE}/policies/1/revisions`)).toBeGreaterThan(before));
  });

  it('shows Loading revisions while the history is pending', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/1/revisions`]: never,
    }));
    await openTab('Policies');
    await openGlobal();
    expect(await screen.findByText('Loading revisions...')).toBeInTheDocument();
  });

  it('shows a revision without a document as a row with no Use button', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/1/revisions`]: ok(listBody([
        { id: 6, policy_id: 1, revision: 2, scope_key: 'global', organization_id: null, document: null, deleted: false, changed_by: 7, created_at: '2026-12-24T10:00:00.123456' },
        { id: 5, policy_id: 1, revision: 1, scope_key: 'global', organization_id: null, document: null, deleted: true, changed_by: 7, created_at: '2026-12-23T10:00:00.123456' },
      ])),
    }));
    await openTab('Policies');
    await openGlobal();
    expect(await screen.findByText('(deleted)')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Use this version' })).toBeNull();
  });
});

describe('Dialog focus fallbacks', () => {
  it('moves focus to the first and last control on Tab and Shift+Tab when focus has left the dialog', () => {
    render(
      <Dialog title="Test" onClose={vi.fn()}>
        <button type="button">first</button>
        <button type="button">last</button>
      </Dialog>,
    );
    document.activeElement.blur();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(screen.getByRole('button', { name: 'first' })).toHaveFocus();
    document.activeElement.blur();
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(screen.getByRole('button', { name: 'last' })).toHaveFocus();
  });

  it('keeps focus on the dialog itself when it has no focusable control', () => {
    render(
      <>
        <button type="button">outside</button>
        <Dialog title="Test" onClose={vi.fn()}>
          <p>Only text</p>
        </Dialog>
      </>,
    );
    screen.getByRole('button', { name: 'outside' }).focus();
    expect(screen.getByRole('dialog')).toHaveFocus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(screen.getByRole('dialog')).toHaveFocus();
  });
});

describe('Enrollment dialog without an organisation id', () => {
  it('says the token joins the signed-in user organisation when no id is known, and lets the expiry change', () => {
    render(<EnrollmentDialog organizationId={null} sendOrganization={false} onClose={vi.fn()} />);
    expect(screen.getByText(/join your organization\./)).toBeInTheDocument();
    const select = screen.getByLabelText('Expires in hours');
    fireEvent.change(select, { target: { value: '72' } });
    expect(select).toHaveValue('72');
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['1', '24', '72', '168']);
  });
});
