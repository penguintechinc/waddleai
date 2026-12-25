// Fix round 2: audit opens on denied connections, a delete that finds a newer revision reloads it,
// the exists conflict clears on a change, late replies are ignored, new drafts are separate,
// focus returns under StrictMode, and organisation ids with a leading zero match their scope key.
import { StrictMode, useState } from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import Dialog from '../components/aiSandbox/Dialog';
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

const ORG_12 = policyRow({ id: 2, scope_key: 'org:12', scope_type: 'org', organization_id: 12, revision: 4 });
const ORG_1 = policyRow({ id: 2, scope_key: 'org:1', scope_type: 'org', organization_id: 1, revision: 4 });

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

async function newOrgDraft(orgId) {
  fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
  fireEvent.change(screen.getByLabelText('Scope'), { target: { value: 'org' } });
  fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: orgId } });
}

/** A promise the test resolves by hand, so a reply can arrive late. */
function deferred() {
  let release;
  const promise = new Promise((resolve) => { release = resolve; });
  return { promise, release };
}

const callsTo = (url) => axios.get.mock.calls.filter(([u]) => u === url).length;
const auditCalls = () => callsTo(`${BASE}/audit`);
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

describe('I1: the audit tab loads denied connections on open', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('sends allowed=false and shows denied rows when the tab opens, without Search', async () => {
    renderAs('admin', defaultRoutes());
    await openTab('Audit');
    expect(await screen.findByText('blocked.example.net')).toBeInTheDocument();
    const call = axios.get.mock.calls.find(([u]) => u === `${BASE}/audit`);
    expect(call[1].params.allowed).toBe('false');
  });

  it('goes to page 1 and sends another request when Search is pressed with unchanged filters', async () => {
    renderAs('admin', defaultRoutes());
    await openTab('Audit');
    await screen.findByText('blocked.example.net');
    const before = auditCalls();
    fireEvent.click(screen.getByRole('button', { name: 'Search audit' }));
    await waitFor(() => expect(auditCalls()).toBe(before + 1));
  });
});

describe('N1: a delete that finds a newer revision reloads it', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('loads the latest revision after a 409, closes the confirmation, and sends it on the next Delete', async () => {
    let current = 3;
    let deletes = 0;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody([policyRow({ revision: current })]))(),
      [`DELETE ${BASE}/policies/1`]: () => {
        deletes += 1;
        if (deletes === 1) {
          current = 5;
          return fail(409, { error: 'stale' })();
        }
        return ok({ status: 'success' })();
      },
    }));
    await openTab('Policies');
    await openGlobal();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText(/The latest saved revision is 5/)).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Discard my draft and use revision 5' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(deletes).toBe(2));
    expect(axios.delete.mock.calls[1][1].params.expected_revision).toBe(5);
  });

  it('says the policy was deleted meanwhile when the delete returns 404 and the list no longer has it', async () => {
    let gone = false;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody(gone ? [] : [policyRow()]))(),
      [`DELETE ${BASE}/policies/1`]: () => {
        gone = true;
        return fail(404, { error: 'not found' })();
      },
    }));
    await openTab('Policies');
    await openGlobal();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    expect(await screen.findByText(/This policy was deleted while you were editing/)).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('button', { name: 'Recreate the policy from my draft' })).toBeInTheDocument();
  });
});

describe('N2: the already-exists conflict clears when the scope or an id changes', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  async function createExisting(setup) {
    renderAs('admin', defaultRoutes({ [`PUT ${BASE}/policies`]: fail(409, { error: 'exists' }) }));
    await openTab('Policies');
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    setup();
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText(/already exists/)).toBeInTheDocument();
  }

  const setScope = (value) => fireEvent.change(screen.getByLabelText('Scope'), { target: { value } });

  it('clears the conflict when the organisation id changes, so Save is offered again', async () => {
    await createExisting(() => { setScope('org'); fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '12' } }); });
    fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '13' } });
    expect(screen.queryByText(/already exists/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Save policy' })).toBeInTheDocument();
  });

  it('clears the conflict when the team id changes, so Save is offered again', async () => {
    await createExisting(() => {
      setScope('team');
      fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '12' } });
      fireEvent.change(screen.getByLabelText('Team ID'), { target: { value: '4' } });
    });
    fireEvent.change(screen.getByLabelText('Team ID'), { target: { value: '5' } });
    expect(screen.queryByText(/already exists/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Save policy' })).toBeInTheDocument();
  });

  it('clears the conflict when the scope changes, so Save is offered again', async () => {
    await createExisting(() => { setScope('org'); fireEvent.change(screen.getByLabelText('Organization ID'), { target: { value: '12' } }); });
    setScope('team');
    expect(screen.queryByText(/already exists/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Save policy' })).toBeInTheDocument();
  });
});

describe('N3: never two dialogs at once', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps one dialog open when Open the existing policy resolves while a discard prompt is showing', async () => {
    const gate = deferred();
    let holding = false;
    renderAs('admin', defaultRoutes({
      [`PUT ${BASE}/policies`]: fail(409, { error: 'exists' }),
      [`GET ${BASE}/policies`]: async () => {
        if (holding) await gate.promise;
        return ok(listBody([policyRow(), ORG_12]))();
      },
    }));
    await openTab('Policies');
    await newOrgDraft('12');
    fireEvent.change(screen.getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 2}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await screen.findByText(/already exists/);
    holding = true;
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    fireEvent.click(screen.getByRole('button', { name: 'global' }));
    expect(await screen.findByRole('dialog', { name: 'Discard unsaved changes?' })).toBeInTheDocument();
    gate.release();
    await settle();
    expect(screen.getAllByRole('dialog')).toHaveLength(1);
  });
});

describe('N4: a late Open the existing policy reply is ignored after the admin moved on', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('does not select the existing policy when the reply arrives after another policy was chosen', async () => {
    const gate = deferred();
    let holding = false;
    renderAs('admin', defaultRoutes({
      [`PUT ${BASE}/policies`]: fail(409, { error: 'exists' }),
      [`GET ${BASE}/policies`]: async () => {
        if (holding) await gate.promise;
        return ok(listBody([policyRow(), ORG_12]))();
      },
    }));
    await openTab('Policies');
    await newOrgDraft('12');
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await screen.findByText(/already exists/);
    holding = true;
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    fireEvent.click(screen.getByRole('button', { name: 'global' }));
    await screen.findByText('Policy global');
    gate.release();
    await settle();
    expect(screen.getByText('Policy global')).toBeInTheDocument();
    expect(screen.queryByText('Policy org:12')).toBeNull();
  });
});

describe('N5: each new draft has its own sequence', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps a second new draft when the save of the first one finishes late', async () => {
    const gate = deferred();
    let holding = false;
    renderAs('admin', defaultRoutes({
      [`PUT ${BASE}/policies`]: async () => {
        if (holding) await gate.promise;
        return ok(okBody(policyRow({ id: 9, scope_key: 'global', revision: 1 })))();
      },
    }));
    await openTab('Policies');
    fireEvent.click(await screen.findByRole('button', { name: 'New policy' }));
    holding = true;
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    fireEvent.click(screen.getByRole('button', { name: 'New policy' }));
    fireEvent.change(screen.getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 7}' } });
    gate.release();
    await settle();
    expect(screen.getByRole('heading', { name: 'New policy' })).toBeInTheDocument();
    expect(screen.getByLabelText('Policy document (JSON)').value).toContain('7');
  });
});

describe('N6: focus returns to the opener under StrictMode', () => {
  it('returns focus to the button that opened the dialog after Escape', () => {
    function Harness() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>Open dialog</button>
          {open ? (
            <Dialog title="Test" onClose={() => setOpen(false)}>
              <button type="button">Inside</button>
            </Dialog>
          ) : null}
        </>
      );
    }
    render(<StrictMode><Harness /></StrictMode>);
    const opener = screen.getByRole('button', { name: 'Open dialog' });
    opener.focus();
    fireEvent.click(opener);
    expect(screen.getByRole('button', { name: 'Inside' })).toHaveFocus();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(opener).toHaveFocus();
  });
});

describe('Organisation ids with a leading zero', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('matches "01" to the org:1 scope key when a policy is created', async () => {
    renderAs('admin', defaultRoutes({
      [`PUT ${BASE}/policies`]: fail(409, { error: 'exists' }),
      [`GET ${BASE}/policies`]: ok(listBody([policyRow(), ORG_1])),
    }));
    await openTab('Policies');
    await newOrgDraft('01');
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    expect(await screen.findByText(/A policy for org:1 already exists/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    expect(await screen.findByText('Policy org:1')).toBeInTheDocument();
  });

  it('previews "01" as organization 1', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies/effective`]: ok({ document: {}, etag: 'sha256:0', unset_fields: [] }),
    }));
    await openTab('Policies');
    fireEvent.change(await screen.findByLabelText('Preview organization ID'), { target: { value: '01' } });
    fireEvent.click(screen.getByRole('button', { name: 'Preview effective policy' }));
    expect(await screen.findByText(/Preview for organization 1, no team/)).toBeInTheDocument();
    const call = axios.get.mock.calls.find(([u]) => u === `${BASE}/policies/effective`);
    expect(call[1].params.organization_id).toBe('1');
  });
});

describe('Use this version on a policy that was deleted and recreated', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('adopts the recreated policy id and revision, so Delete targets the current policy', async () => {
    let recreated = false;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => ok(listBody(recreated
        ? [policyRow({ id: 2, revision: 7 })]
        : [policyRow()]))(),
      [`GET ${BASE}/policies/1/revisions`]: () => {
        recreated = true;
        return ok(listBody([
          { id: 4, policy_id: 1, revision: 3, scope_key: 'global', organization_id: null, document: policyRow().document, deleted: false, changed_by: 7, created_at: '2026-12-24T10:00:00.123456' },
        ]))();
      },
      [`DELETE ${BASE}/policies/2`]: ok({ status: 'success' }),
    }));
    await openTab('Policies');
    await openGlobal();
    const listed = callsTo(`${BASE}/policies`);
    fireEvent.click(await screen.findByRole('button', { name: 'Use this version' }));
    await waitFor(() => expect(callsTo(`${BASE}/policies`)).toBeGreaterThan(listed));
    await settle();
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    await waitFor(() => expect(axios.delete).toHaveBeenCalled());
    const [url, config] = axios.delete.mock.calls[0];
    expect(url).toBe(`${BASE}/policies/2`);
    expect(config.params.expected_revision).toBe(7);
  });
});
