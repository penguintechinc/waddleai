// Fix round 3: "Use this version" shows the saved state before anything is sent, "use revision N" adopts the
// recreated policy's id, the page-level discard prompt blocks the policies tab, and a delete conflict says
// nothing was deleted and hides a save that would change nothing.
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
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

const DOC_OLD = { version: 1, marker: 'revision-two' };
const DOC_B = { version: 2, marker: 'recreated-by-b' };
const ORG_12 = policyRow({ id: 2, scope_key: 'org:12', scope_type: 'org', organization_id: 12, revision: 4 });

function renderAs(routes) {
  useAuth.mockReturnValue({ user: userFor('admin') });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openGlobal() {
  fireEvent.click(await screen.findByRole('tab', { name: 'Policies' }));
  fireEvent.click(await screen.findByRole('button', { name: 'global' }));
  await screen.findByText('Policy global');
}

const callsTo = (url) => axios.get.mock.calls.filter(([u]) => u === url).length;
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

describe('Use this version does not send anything before the admin saves', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('loads the old document, sends its revision on Save, and shows the recreated policy on the 409 panel', async () => {
    let list = [policyRow({ revision: 3 })];
    renderAs(defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody(list))(),
      [`GET ${BASE}/policies/1/revisions`]: ok(listBody([
        { id: 4, policy_id: 1, revision: 2, scope_key: 'global', organization_id: null, document: DOC_OLD, deleted: false, changed_by: 7, created_at: '2026-12-24T10:00:00' },
      ])),
      [`PUT ${BASE}/policies`]: (args) => {
        // The server holds revision 7 (B's recreated policy). Only the recreated revision would succeed.
        if (args.body.expected_revision === 7) return ok(okBody(policyRow({ id: 9, revision: 8 })))();
        return fail(409, { error: 'stale' })();
      },
    }));
    await openGlobal();
    list = [policyRow({ id: 9, revision: 7, document: DOC_B })];
    fireEvent.click(await screen.findByRole('button', { name: 'Use this version' }));
    // Any lookup that Use this version starts has time to finish before Save is pressed.
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await waitFor(() => expect(axios.put).toHaveBeenCalledTimes(1));
    expect(axios.put.mock.calls[0][1].expected_revision).toBe(3);
    expect(await screen.findByText(/The latest saved revision is 7/)).toBeInTheDocument();
    expect(screen.getByLabelText('Latest saved document')).toHaveTextContent('recreated-by-b');
  });
});

describe('use revision N adopts the recreated policy id', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  function recreatedAs9(extra = {}) {
    let list = [policyRow({ id: 1, revision: 3 })];
    const routes = defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody(list))(),
      [`DELETE ${BASE}/policies/1`]: fail(404, { error: 'not found' }),
      [`DELETE ${BASE}/policies/9`]: ok({ status: 'success' }),
      [`GET ${BASE}/policies/9/revisions`]: ok(listBody([])),
      ...extra,
    });
    renderAs(routes);
    return { setList: (rows) => { list = rows; } };
  }

  it('sends the next Delete to id 9 with revision 7 after "Discard my draft and use revision 7"', async () => {
    const { setList } = recreatedAs9();
    await openGlobal();
    setList([policyRow({ id: 9, revision: 7 })]);
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Discard my draft and use revision 7' }));
    await waitFor(() => expect(callsTo(`${BASE}/policies/9/revisions`)).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(axios.delete).toHaveBeenCalledTimes(2));
    const [url, config] = axios.delete.mock.calls[1];
    expect(url).toBe(`${BASE}/policies/9`);
    expect(config.params.expected_revision).toBe(7);
  });

  it('sends the next Delete to id 9 after "Save my draft over revision 7"', async () => {
    const { setList } = recreatedAs9({
      [`PUT ${BASE}/policies`]: ok(okBody(policyRow({ id: 9, revision: 8 }))),
    });
    await openGlobal();
    setList([policyRow({ id: 9, revision: 7 })]);
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    fireEvent.change(await screen.findByLabelText('Policy document (JSON)'), { target: { value: '{"version": 5}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save my draft over revision 7' }));
    await waitFor(() => expect(axios.put).toHaveBeenCalledTimes(1));
    expect(axios.put.mock.calls[0][1].expected_revision).toBe(7);
    // The save invalidates the policy list; the saved policy is now revision 8.
    setList([policyRow({ id: 9, revision: 8 })]);
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(axios.delete).toHaveBeenCalledTimes(2));
    expect(axios.delete.mock.calls[1][0]).toBe(`${BASE}/policies/9`);
    expect(axios.delete.mock.calls[1][1].params.expected_revision).toBe(8);
  });
});

describe('the page discard prompt blocks the policies tab', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('shows one prompt when Open the existing policy resolves while the Machines tab prompt is up', async () => {
    let holding = false;
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    renderAs(defaultRoutes({
      [`PUT ${BASE}/policies`]: fail(409, { error: 'exists' }),
      [`GET ${BASE}/policies`]: async () => {
        if (holding) await gate;
        return ok(listBody([policyRow(), ORG_12]))();
      },
    }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Policies' }));
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'org' } });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '12' } });
    fireEvent.change(screen.getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 2}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await screen.findByText(/already exists/);
    holding = true;
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    fireEvent.click(screen.getByRole('tab', { name: 'Machines' }));
    expect(await screen.findByRole('dialog', { name: 'Discard unsaved changes?' })).toBeInTheDocument();
    release();
    await settle();
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
  });
});

describe('a delete conflict says nothing was deleted and hides a save that changes nothing', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  function conflictOnDelete() {
    let current = 3;
    renderAs(defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody([policyRow({ revision: current })]))(),
      [`DELETE ${BASE}/policies/1`]: () => {
        current = 5;
        return fail(409, { error: 'stale' })();
      },
    }));
  }

  it('says "Not deleted" and offers no save when the draft has no edits', async () => {
    conflictOnDelete();
    await openGlobal();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText(/Not deleted/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save my draft over revision 5' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Discard my draft and use revision 5' })).toBeInTheDocument();
  });

  it('keeps the save offered when the draft has edits', async () => {
    conflictOnDelete();
    await openGlobal();
    fireEvent.change(screen.getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 9}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText(/Not deleted/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save my draft over revision 5' })).toBeInTheDocument();
  });
});
