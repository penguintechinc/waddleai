import { useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useAuth } from '../contexts/AuthContext';
import { listPolicies, retryUnlessClientError } from '../api/aiSandbox';
import AuditTab from '../components/aiSandbox/AuditTab';
import ConfirmDialog from '../components/aiSandbox/ConfirmDialog';
import LoadFailure from '../components/aiSandbox/LoadFailure';
import MachinesTab from '../components/aiSandbox/MachinesTab';
import PoliciesTab from '../components/aiSandbox/PoliciesTab';
import SandboxesTab from '../components/aiSandbox/SandboxesTab';
import './AiSandbox.css';

const TABS = [
  { id: 'policies', label: 'Policies' },
  { id: 'machines', label: 'Machines' },
  { id: 'sandboxes', label: 'Sandboxes' },
  { id: 'audit', label: 'Audit' },
];

const ALLOWED_ROLES = ['admin', 'resource_manager'];

/**
 * AI sandbox admin page: policies, machines, sandboxes and audit. The API is the authority on every action.
 * A failed background refresh shows a banner and keeps the tabs mounted, so drafts and one-time tokens survive.
 */
export default function AiSandbox() {
  const { user } = useAuth();
  const role = user?.role;
  const isAdmin = role === 'admin';
  const allowed = ALLOWED_ROLES.includes(role);

  const [tab, setTab] = useState('policies');
  const [dirty, setDirty] = useState(false);
  const [pendingTab, setPendingTab] = useState(null);
  const tabRefs = useRef({});

  // One cheap read doubles as the feature-flag probe. Only a 404 with no data yet means "flag off".
  const probe = useQuery({
    queryKey: ['ai-sandbox', 'policies', 1],
    queryFn: () => listPolicies({ page: 1, limit: 20 }),
    enabled: allowed,
    retry: retryUnlessClientError,
  });

  /** Returns true when the tab is now shown (or already was), false when a confirm is pending. */
  function requestTab(id) {
    if (id === tab) return true;
    if (dirty) {
      setPendingTab(id);
      return false;
    }
    setTab(id);
    return true;
  }

  function onTabKeyDown(event) {
    const index = TABS.findIndex((t) => t.id === tab);
    let next = null;
    if (event.key === 'ArrowRight') next = (index + 1) % TABS.length;
    if (event.key === 'ArrowLeft') next = (index - 1 + TABS.length) % TABS.length;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = TABS.length - 1;
    if (next === null) return;
    event.preventDefault();
    const id = TABS[next].id;
    if (requestTab(id)) tabRefs.current[id]?.focus();
  }

  if (!allowed) {
    return (
      <div className="ai-page">
        <h1 className="ai-page-title">AI Sandbox</h1>
        <p role="alert" className="alert-error">You do not have access to the AI sandbox. Ask a platform admin for the AI sandbox role.</p>
      </div>
    );
  }

  if (probe.isPending) {
    return (
      <div className="ai-page">
        <h1 className="ai-page-title">AI Sandbox</h1>
        <p role="status">Loading...</p>
      </div>
    );
  }

  const hasData = Boolean(probe.data);

  if (probe.isError && !hasData) {
    if (probe.error.status === 404) {
      return (
        <div className="ai-page">
          <h1 className="ai-page-title">AI Sandbox</h1>
          <p role="status" className="ai-disabled">AI sandbox is not enabled on this server. Ask an operator to turn on the feature flag.</p>
        </div>
      );
    }
    return (
      <div className="ai-page">
        <h1 className="ai-page-title">AI Sandbox</h1>
        <LoadFailure error={probe.error} what="the AI sandbox" onRetry={() => probe.refetch()} />
      </div>
    );
  }

  return (
    <div className="ai-page">
      <h1 className="ai-page-title">AI Sandbox</h1>
      {probe.isError && probe.error.status === 404 ? (
        <p role="alert" className="alert-error">AI sandbox is no longer enabled on this server. Changes will fail until it is turned on again.</p>
      ) : null}
      {probe.isError && probe.error.status !== 404 ? (
        <LoadFailure error={probe.error} what="the AI sandbox" hasData onRetry={() => probe.refetch()} />
      ) : null}
      <div role="tablist" aria-label="AI sandbox sections" className="ai-tabs" onKeyDown={onTabKeyDown}>
        {TABS.map((t) => {
          const selected = t.id === tab;
          return (
            <button
              key={t.id}
              ref={(node) => {
                tabRefs.current[t.id] = node;
              }}
              id={`ai-tab-${t.id}`}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-controls={`ai-panel-${t.id}`}
              tabIndex={selected ? 0 : -1}
              className={selected ? 'ai-tab ai-tab-active' : 'ai-tab'}
              onClick={() => requestTab(t.id)}
            >
              {t.label}
            </button>
          );
        })}
      </div>

      <div role="tabpanel" id={`ai-panel-${tab}`} aria-labelledby={`ai-tab-${tab}`}>
        {tab === 'policies' ? (
          <PoliciesTab
            isAdmin={isAdmin}
            ownOrgId={user?.organization_id}
            onDirtyChange={setDirty}
            promptOpen={pendingTab !== null}
          />
        ) : null}
        {tab === 'machines' ? <MachinesTab isAdmin={isAdmin} organizationId={user?.organization_id} /> : null}
        {tab === 'sandboxes' ? <SandboxesTab /> : null}
        {tab === 'audit' ? <AuditTab /> : null}
      </div>

      {pendingTab ? (
        <ConfirmDialog
          title="Discard unsaved changes?"
          confirmLabel="Discard changes"
          cancelLabel="Keep editing"
          onConfirm={() => {
            const target = pendingTab;
            setPendingTab(null);
            setDirty(false);
            setTab(target);
          }}
          onCancel={() => setPendingTab(null)}
        >
          <p>Your policy draft has changes that have not been saved.</p>
        </ConfirmDialog>
      ) : null}
    </div>
  );
}
