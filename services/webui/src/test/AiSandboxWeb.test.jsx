// Web fixes for the machine enrollment page and the policy editor: optional team and admin organisation on
// enrollment, 400s shown at their field, org and team columns on the machines table, the "Not deleted" text
// kept on a failed reload, and a late reply that must not move the discard target.
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import AiSandbox from '../pages/AiSandbox';
import { useAuth } from '../contexts/AuthContext';
import {
  BASE,
  MACHINE_ID,
  ok,
  fail,
  okBody,
  listBody,
  policyRow,
  machineRow,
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
const TOKEN_OK = ok(okBody({ id: 9, token: 'wadd_enroll_X' }), 201);

function renderAs(role, routes) {
  useAuth.mockReturnValue({ user: userFor(role) });
  installAxios(axios, routes);
  return renderWithClient(<AiSandbox />);
}

async function openMachines() {
  fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Create enrollment token' }));
  return screen.findByRole('dialog');
}

async function fillLabel(dialog) {
  fireEvent.change(within(dialog).getByLabelText(/^Label/), { target: { value: 'laptop' } });
}

describe('U1: enrollment can name a team, and an admin names the organisation', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('defaults the admin organisation to their own and sends the team when one is given', async () => {
    const post = vi.fn(TOKEN_OK);
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    const dialog = await openMachines();
    expect(within(dialog).getByLabelText('Organization ID (required)')).toHaveValue('1');
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: '4' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][0].body).toMatchObject({ organization_id: 1, team_id: 4, label: 'laptop' });
  });

  it('sends no team when the field is left empty', async () => {
    const post = vi.fn(TOKEN_OK);
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][0].body).not.toHaveProperty('team_id');
  });

  it('refuses a non-numeric team and an empty organisation before sending', async () => {
    const post = vi.fn(TOKEN_OK);
    renderAs('admin', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: 'four' } });
    fireEvent.change(within(dialog).getByLabelText('Organization ID (required)'), { target: { value: '' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    expect(await within(dialog).findByText(/Team ID must contain digits only/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Organization ID must contain digits only/)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
  });

  it('shows a 400 that names the team field next to the team field', async () => {
    renderAs('admin', defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: fail(400, { error: 'team_id is not valid', field: 'team_id' }),
    }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: '4' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    const alert = await within(dialog).findByText('team_id is not valid');
    const teamGroup = within(dialog).getByLabelText('Team ID (optional)').closest('.form-group');
    expect(teamGroup).toContainElement(alert);
  });

  it('says that without a team no team policy applies and that a team cannot be assigned later', async () => {
    renderAs('admin', defaultRoutes());
    const dialog = await openMachines();
    expect(within(dialog).getByText(/Without a team, no team policy applies/)).toBeInTheDocument();
    expect(within(dialog).getByText(/cannot be assigned later/)).toBeInTheDocument();
  });

  it('gives a non-admin no organisation field and sends no organisation', async () => {
    const post = vi.fn(TOKEN_OK);
    renderAs('resource_manager', defaultRoutes({ [`POST ${BASE}/enrollment-tokens`]: post }));
    const dialog = await openMachines();
    expect(within(dialog).queryByLabelText('Organization ID (required)')).toBeNull();
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: '7' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(post.mock.calls[0][0].body).toMatchObject({ team_id: 7 });
    expect(post.mock.calls[0][0].body).not.toHaveProperty('organization_id');
  });
});

describe('U1: the machines table shows the organisation and the team', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('adds Organization and Team columns with the ids, and a dash for no team', async () => {
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/machines`]: ok(listBody([
        machineRow({ machine_id: MACHINE_ID, name: 'with-team', organization_id: 1, team_id: 4 }),
        machineRow({ machine_id: '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d', name: 'no-team', organization_id: 2, team_id: null }),
      ])),
    }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Machines' }));
    const table = await screen.findByRole('table');
    const headers = within(table).getAllByRole('columnheader').map((th) => th.textContent);
    expect(headers).toEqual(expect.arrayContaining(['Organization', 'Team']));
    const teamCol = headers.indexOf('Team');
    const cellText = (name) => within(table).getByText(name).closest('tr').querySelectorAll('td')[teamCol].textContent;
    expect(cellText('with-team')).toBe('4');
    expect(cellText('no-team')).toBe('\u2014');
  });
});

describe('U2: the Not deleted text and Try again survive a failed reload', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps Not deleted on the unknown panel, and Try again keeps it on the recovered panel', async () => {
    let reloadFails = false;
    renderAs('admin', defaultRoutes({
      [`GET ${BASE}/policies`]: () => (reloadFails ? fail(500, { error: 'boom' })() : ok(listBody([policyRow({ revision: 3 })]))()),
      [`DELETE ${BASE}/policies/1`]: () => {
        reloadFails = true;
        return fail(409, { error: 'stale' })();
      },
    }));
    fireEvent.click(await screen.findByRole('tab', { name: 'Policies' }));
    fireEvent.click(await screen.findByRole('button', { name: 'global' }));
    await screen.findByText('Policy global');
    fireEvent.click(screen.getByRole('button', { name: 'Delete policy' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Delete policy' }));
    const unknown = await screen.findByText(/Could not load the latest revision/);
    expect(unknown.closest('[role="alert"]')).toHaveTextContent('Not deleted.');
    reloadFails = false;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText(/Someone saved this policy/)).toBeInTheDocument();
    expect(screen.getByText(/Not deleted\./)).toBeInTheDocument();
  });
});

describe('U4: a late Open the existing policy reply does not move the discard target', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('keeps Discard changes pointed at the policy the admin chose while the reply was pending', async () => {
    let holding = false;
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    renderAs('admin', defaultRoutes({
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
    fireEvent.change(screen.getByLabelText('Policy document (JSON)'), { target: { value: '{"version": 1, "mine": true}' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save policy' }));
    await screen.findByText(/already exists/);

    holding = true;
    fireEvent.click(screen.getByRole('button', { name: 'Open the existing policy' }));
    fireEvent.click(screen.getByRole('button', { name: 'global' }));
    const prompt = await screen.findByRole('dialog', { name: 'Discard unsaved changes?' });

    release();
    await new Promise((resolve) => setTimeout(resolve, 30));
    fireEvent.click(within(prompt).getByRole('button', { name: 'Discard changes' }));
    expect(await screen.findByText('Policy global')).toBeInTheDocument();
    expect(screen.queryByText('Policy org:12')).toBeNull();
  });
});

describe('C: a 404 on enrollment names the field that may be wrong', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('an admin with no team gets "No such organization" at the organisation field', async () => {
    renderAs('admin', defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: fail(404, { error: 'Not found' }),
    }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    const alert = await within(dialog).findByText('No such organization.');
    const orgGroup = within(dialog).getByLabelText(/^Organization ID/).closest('.form-group');
    expect(orgGroup).toContainElement(alert);
  });

  it('a team on a non-admin request gets "No such team in this organization" at the team field', async () => {
    renderAs('resource_manager', defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: fail(404, { error: 'Not found' }),
    }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: '4' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    const alert = await within(dialog).findByText('No such team in this organization.');
    const teamGroup = within(dialog).getByLabelText('Team ID (optional)').closest('.form-group');
    expect(teamGroup).toContainElement(alert);
  });

  it('an admin with a team gets one message at both fields, because either id may be the wrong one', async () => {
    renderAs('admin', defaultRoutes({
      [`POST ${BASE}/enrollment-tokens`]: fail(404, { error: 'Not found' }),
    }));
    const dialog = await openMachines();
    await fillLabel(dialog);
    fireEvent.change(within(dialog).getByLabelText('Team ID (optional)'), { target: { value: '4' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create token' }));
    const texts = await within(dialog).findAllByText(
      'Either the organization or the team was not found. Check both IDs.',
    );
    expect(texts).toHaveLength(2);
  });
});
