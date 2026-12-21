import { useState, useEffect } from 'react';
import {
  useOpenShellConfig,
  useUpdateOpenShellConfig,
  useResetOpenShellConfig,
  useOpenShellClientProfile,
  useLintOpenShellPolicy,
  useOpenShellBundles,
} from '../hooks/useOpenShell';
import './OpenShell.css';

const AGENT_OPTIONS = ['claude', 'codex', 'agy', 'opencode'];

const PENGUIND_COMMANDS = [
  { agent: 'claude', command: 'penguind waddleai sandbox --claude' },
  { agent: 'codex', command: 'penguind waddleai sandbox --codex' },
  { agent: 'agy', command: 'penguind waddleai sandbox --agy' },
  { agent: 'opencode', command: 'penguind waddleai sandbox --opencode' },
];

const DEFAULT_FORM = {
  enabled: false,
  gateway_url: '',
  policy_name: 'penguintech-agent-default',
  compute_driver: 'vm',
  allow_unauthenticated_users: false,
  max_sandboxes_per_tenant: 16,
  sandbox_idle_timeout_seconds: 1800,
  policy_prover_enabled: true,
  enforce_waddleai_proxy: true,
  client_bootstrap_enabled: true,
  compute: {
    driver: 'openshell-driver-vm',
    rootfs_immutable: true,
    rootfs_ephemeral_overlay: true,
    vcpus: 4,
    memory_mib: 8192,
    overlay_disk_gib: 20,
    enable_bind_mounts: true,
    allow_driver_config: true,
    sandbox_uid: 1000,
    sandbox_gid: 1000,
    resource_admission_enabled: false,
  },
  network: {
    default_egress: 'deny',
    audit_blocked: true,
    deny_cidrs_text: '',
    allow_domains_text: '',
    allow_local_proxies_text: '',
  },
  credentials: {
    mode: 'proxy-inject',
    allow_sandbox_env_secrets: false,
    source: 'system-keychain',
    keychain_service: 'penguintech-openshell',
    keys: [],
  },
  filesystem: {
    workspace_rw: true,
    include_workdir: true,
    read_only_text: '',
    read_write_text: '',
    deny_host_paths_text: '',
  },
  landlock: {
    compatibility: 'best_effort',
  },
  safe_fetch: {
    enabled: true,
    searxng_url: 'http://127.0.0.1:18888',
    max_bytes: 2097152,
    timeout_seconds: 15,
    dnsbl_enabled: true,
    cloudflare_malware_dns: true,
    urlhaus_enabled: true,
    sanitize_prompt_injections: true,
    deny_domains_text: '',
  },
  sandbox_runtime: {
    openshell_version: '',
    default_rootfs_path: '',
    ephemeral_no_keep: true,
    max_bind_mounts: 16,
    vm_local_keyring: true,
    agy_disable_terminal_sandbox: false,
    agy_color_scheme: 'dark',
    enabled_agents: [...AGENT_OPTIONS],
  },
  display: {
    enabled: false,
    backend: 'wayland',
    wayland_display: 'wayland-0',
    x11_display: ':0',
    xdg_runtime_dir: '/run/user/1000',
    disable_dbus_keyring_when_headless: true,
  },
  allowed_binaries_text: '',
  custom_policy_yaml: '',
};

function splitLines(text) {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

function formatLocalProxies(list) {
  return (list || []).map((item) => `${item.name}=${item.target}`).join('\n');
}

function parseLocalProxies(text) {
  return splitLines(text)
    .map((line) => {
      const idx = line.indexOf('=');
      if (idx <= 0) return null;
      return { name: line.slice(0, idx).trim(), target: line.slice(idx + 1).trim() };
    })
    .filter(Boolean);
}

/**
 * OpenShell Server & Client Configuration page.
 * Pre-populated with PenguinTech's base gateway.toml (Schema v2) and OpenShell
 * Policy Schema v1 defaults; every toggle, resource limit, network rule,
 * safe-fetch guard, sandbox runtime setting, credential binding, and filesystem
 * boundary is editable here (as well as via REST API, MCP, and CLI).
 */
function OpenShell() {
  const { data: config, isLoading, error: loadError } = useOpenShellConfig();
  const updateMutation = useUpdateOpenShellConfig();
  const resetMutation = useResetOpenShellConfig();
  const lintMutation = useLintOpenShellPolicy();
  const { data: clientProfile } = useOpenShellClientProfile({
    enabled: Boolean(config?.client_bootstrap_enabled),
  });
  const { data: bundlesData, error: bundlesError } = useOpenShellBundles({
    enabled: Boolean(config),
  });

  const [form, setForm] = useState(DEFAULT_FORM);
  const [previewTab, setPreviewTab] = useState('gateway');
  const [statusMessage, setStatusMessage] = useState(null);
  const [formError, setFormError] = useState(null);
  const [lintResult, setLintResult] = useState(null);
  const [lintError, setLintError] = useState(null);
  const [copiedAgent, setCopiedAgent] = useState(null);

  useEffect(() => {
    if (!config) return;
    const compute = config.compute || {};
    const network = config.network || {};
    const credentials = config.credentials || {};
    const filesystem = config.filesystem || {};
    const landlock = config.landlock || {};
    const safeFetch = config.safe_fetch || {};
    const sandboxRuntime = config.sandbox_runtime || {};
    const display = config.display || {};
    setForm({
      enabled: Boolean(config.enabled),
      gateway_url: config.gateway_url || config.bundled_gateway_url || '',
      policy_name: config.policy_name || 'penguintech-agent-default',
      compute_driver: config.compute_driver || 'vm',
      allow_unauthenticated_users: Boolean(config.allow_unauthenticated_users),
      max_sandboxes_per_tenant: config.max_sandboxes_per_tenant ?? 16,
      sandbox_idle_timeout_seconds: config.sandbox_idle_timeout_seconds ?? 1800,
      policy_prover_enabled: Boolean(config.policy_prover_enabled),
      enforce_waddleai_proxy: Boolean(config.enforce_waddleai_proxy),
      client_bootstrap_enabled: Boolean(config.client_bootstrap_enabled),
      compute: {
        driver: compute.driver || 'openshell-driver-vm',
        rootfs_immutable: compute.rootfs_immutable ?? true,
        rootfs_ephemeral_overlay: compute.rootfs_ephemeral_overlay ?? true,
        vcpus: compute.vcpus ?? 4,
        memory_mib: compute.memory_mib ?? 8192,
        overlay_disk_gib: compute.overlay_disk_gib ?? 20,
        enable_bind_mounts: compute.enable_bind_mounts ?? true,
        allow_driver_config: compute.allow_driver_config ?? true,
        sandbox_uid: compute.sandbox_uid ?? 1000,
        sandbox_gid: compute.sandbox_gid ?? 1000,
        resource_admission_enabled: Boolean(compute.resource_admission_enabled),
      },
      network: {
        default_egress: network.default_egress || 'deny',
        audit_blocked: network.audit_blocked ?? true,
        deny_cidrs_text: (network.deny_cidrs || []).join('\n'),
        allow_domains_text: (network.allow_domains || []).join('\n'),
        allow_local_proxies_text: formatLocalProxies(network.allow_local_proxies),
      },
      credentials: {
        mode: credentials.mode || 'proxy-inject',
        allow_sandbox_env_secrets: Boolean(credentials.allow_sandbox_env_secrets),
        source: credentials.source || 'system-keychain',
        keychain_service: credentials.keychain_service || 'penguintech-openshell',
        keys: (credentials.keys || []).map((k) => ({
          name: k.name || '',
          target_domain: k.target_domain || '',
          header: k.header || '',
          prefix: k.prefix || '',
        })),
      },
      filesystem: {
        workspace_rw: filesystem.workspace_rw ?? true,
        include_workdir: filesystem.include_workdir ?? true,
        read_only_text: (filesystem.read_only || []).join('\n'),
        read_write_text: (filesystem.read_write || []).join('\n'),
        deny_host_paths_text: (filesystem.deny_host_paths || []).join('\n'),
      },
      landlock: {
        compatibility: landlock.compatibility || 'best_effort',
      },
      safe_fetch: {
        enabled: safeFetch.enabled ?? true,
        searxng_url: safeFetch.searxng_url || 'http://127.0.0.1:18888',
        max_bytes: safeFetch.max_bytes ?? 2097152,
        timeout_seconds: safeFetch.timeout_seconds ?? 15,
        dnsbl_enabled: safeFetch.dnsbl_enabled ?? true,
        cloudflare_malware_dns: safeFetch.cloudflare_malware_dns ?? true,
        urlhaus_enabled: safeFetch.urlhaus_enabled ?? true,
        sanitize_prompt_injections: safeFetch.sanitize_prompt_injections ?? true,
        deny_domains_text: (safeFetch.deny_domains || []).join('\n'),
      },
      sandbox_runtime: {
        openshell_version: sandboxRuntime.openshell_version || '',
        default_rootfs_path: sandboxRuntime.default_rootfs_path || '',
        ephemeral_no_keep: sandboxRuntime.ephemeral_no_keep ?? true,
        max_bind_mounts: sandboxRuntime.max_bind_mounts ?? 16,
        vm_local_keyring: sandboxRuntime.vm_local_keyring ?? true,
        agy_disable_terminal_sandbox: Boolean(sandboxRuntime.agy_disable_terminal_sandbox),
        agy_color_scheme: sandboxRuntime.agy_color_scheme || 'dark',
        enabled_agents: Array.isArray(sandboxRuntime.enabled_agents)
          ? sandboxRuntime.enabled_agents
          : [...AGENT_OPTIONS],
      },
      display: {
        enabled: Boolean(display.enabled),
        backend: display.backend || 'wayland',
        wayland_display: display.wayland_display || 'wayland-0',
        x11_display: display.x11_display || ':0',
        xdg_runtime_dir: display.xdg_runtime_dir || '/run/user/1000',
        disable_dbus_keyring_when_headless: display.disable_dbus_keyring_when_headless ?? true,
      },
      allowed_binaries_text: (config.allowed_binaries || []).join('\n'),
      custom_policy_yaml: config.custom_policy_yaml || '',
    });
  }, [config]);

  const updateSection = (section, patch) => {
    setForm((prev) => ({ ...prev, [section]: { ...prev[section], ...patch } }));
  };

  const toggleEnabledAgent = (agent) => {
    setForm((prev) => {
      const current = prev.sandbox_runtime.enabled_agents;
      const next = current.includes(agent)
        ? current.filter((item) => item !== agent)
        : [...current, agent];
      return {
        ...prev,
        sandbox_runtime: { ...prev.sandbox_runtime, enabled_agents: next },
      };
    });
  };

  const updateCredentialKey = (index, field, value) => {
    setForm((prev) => {
      const next = prev.credentials.keys.map((row, idx) =>
        idx === index ? { ...row, [field]: value } : row,
      );
      return { ...prev, credentials: { ...prev.credentials, keys: next } };
    });
  };

  const addCredentialKey = () => {
    setForm((prev) => ({
      ...prev,
      credentials: {
        ...prev.credentials,
        keys: [
          ...prev.credentials.keys,
          { name: '', target_domain: '', header: 'Authorization', prefix: 'Bearer ' },
        ],
      },
    }));
  };

  const removeCredentialKey = (index) => {
    setForm((prev) => ({
      ...prev,
      credentials: {
        ...prev.credentials,
        keys: prev.credentials.keys.filter((_, idx) => idx !== index),
      },
    }));
  };

  const handleLintPolicy = async () => {
    setLintResult(null);
    setLintError(null);
    try {
      const res = await lintMutation.mutateAsync(form.custom_policy_yaml.trim() || undefined);
      setLintResult({
        valid: Boolean(res?.valid),
        errors: Array.isArray(res?.errors) ? res.errors : [],
      });
    } catch (err) {
      setLintError(err.message || 'Failed to lint policy YAML');
    }
  };

  const handleCopyCommand = async (agent, command) => {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(command);
      } catch {
        // Ignore clipboard permission denials in headless or non-secure contexts.
      }
    }
    setCopiedAgent(agent);
  };

  const handleSave = async (e) => {
    e.preventDefault();
    setFormError(null);
    setStatusMessage(null);
    try {
      await updateMutation.mutateAsync({
        enabled: form.enabled,
        gateway_url: form.gateway_url.trim(),
        policy_name: form.policy_name.trim(),
        compute_driver: form.compute_driver,
        allow_unauthenticated_users: form.allow_unauthenticated_users,
        max_sandboxes_per_tenant: Number(form.max_sandboxes_per_tenant),
        sandbox_idle_timeout_seconds: Number(form.sandbox_idle_timeout_seconds),
        policy_prover_enabled: form.policy_prover_enabled,
        enforce_waddleai_proxy: form.enforce_waddleai_proxy,
        client_bootstrap_enabled: form.client_bootstrap_enabled,
        compute: {
          driver: form.compute.driver,
          rootfs_immutable: form.compute.rootfs_immutable,
          rootfs_ephemeral_overlay: form.compute.rootfs_ephemeral_overlay,
          vcpus: Number(form.compute.vcpus),
          memory_mib: Number(form.compute.memory_mib),
          overlay_disk_gib: Number(form.compute.overlay_disk_gib),
          enable_bind_mounts: form.compute.enable_bind_mounts,
          allow_driver_config: form.compute.allow_driver_config,
          sandbox_uid: Number(form.compute.sandbox_uid),
          sandbox_gid: Number(form.compute.sandbox_gid),
          resource_admission_enabled: form.compute.resource_admission_enabled,
        },
        network: {
          default_egress: form.network.default_egress,
          audit_blocked: form.network.audit_blocked,
          deny_cidrs: splitLines(form.network.deny_cidrs_text),
          allow_domains: splitLines(form.network.allow_domains_text),
          allow_local_proxies: parseLocalProxies(form.network.allow_local_proxies_text),
        },
        credentials: {
          mode: form.credentials.mode,
          allow_sandbox_env_secrets: form.credentials.allow_sandbox_env_secrets,
          source: form.credentials.source,
          keychain_service: form.credentials.keychain_service.trim(),
          keys: form.credentials.keys.filter((k) => k.name.trim() && k.target_domain.trim()),
        },
        filesystem: {
          workspace_rw: form.filesystem.workspace_rw,
          include_workdir: form.filesystem.include_workdir,
          read_only: splitLines(form.filesystem.read_only_text),
          read_write: splitLines(form.filesystem.read_write_text),
          deny_host_paths: splitLines(form.filesystem.deny_host_paths_text),
        },
        landlock: {
          compatibility: form.landlock.compatibility,
        },
        safe_fetch: {
          enabled: form.safe_fetch.enabled,
          searxng_url: form.safe_fetch.searxng_url.trim(),
          max_bytes: Number(form.safe_fetch.max_bytes),
          timeout_seconds: Number(form.safe_fetch.timeout_seconds),
          dnsbl_enabled: form.safe_fetch.dnsbl_enabled,
          cloudflare_malware_dns: form.safe_fetch.cloudflare_malware_dns,
          urlhaus_enabled: form.safe_fetch.urlhaus_enabled,
          sanitize_prompt_injections: form.safe_fetch.sanitize_prompt_injections,
          deny_domains: splitLines(form.safe_fetch.deny_domains_text),
        },
        sandbox_runtime: {
          openshell_version: form.sandbox_runtime.openshell_version.trim(),
          default_rootfs_path: form.sandbox_runtime.default_rootfs_path.trim(),
          ephemeral_no_keep: form.sandbox_runtime.ephemeral_no_keep,
          max_bind_mounts: Number(form.sandbox_runtime.max_bind_mounts),
          vm_local_keyring: form.sandbox_runtime.vm_local_keyring,
          agy_disable_terminal_sandbox: form.sandbox_runtime.agy_disable_terminal_sandbox,
          agy_color_scheme: form.sandbox_runtime.agy_color_scheme.trim(),
          enabled_agents: form.sandbox_runtime.enabled_agents,
        },
        display: {
          enabled: form.display.enabled,
          backend: form.display.backend,
          wayland_display: form.display.wayland_display.trim(),
          x11_display: form.display.x11_display.trim(),
          xdg_runtime_dir: form.display.xdg_runtime_dir.trim(),
          disable_dbus_keyring_when_headless: form.display.disable_dbus_keyring_when_headless,
        },
        allowed_binaries: splitLines(form.allowed_binaries_text),
        custom_policy_yaml: form.custom_policy_yaml,
      });
      setStatusMessage('OpenShell server configuration saved successfully');
    } catch (err) {
      setFormError(err.message || 'Failed to save OpenShell configuration');
    }
  };

  const handleReset = async () => {
    setFormError(null);
    setStatusMessage(null);
    setLintResult(null);
    setLintError(null);
    try {
      await resetMutation.mutateAsync();
      setStatusMessage('OpenShell configuration reset to PenguinTech base defaults');
    } catch (err) {
      setFormError(err.message || 'Failed to reset OpenShell configuration');
    }
  };

  if (isLoading) {
    return <div className="loading">Loading OpenShell configuration...</div>;
  }

  const bundles = Array.isArray(bundlesData?.bundles) ? bundlesData.bundles : [];

  return (
    <div className="openshell-page">
      <div className="page-header">
        <div>
          <h1>OpenShell Server &amp; Sandboxes</h1>
          <p className="subtitle">
            Base defaults match PenguinTech&apos;s gateway.toml (v2) and OpenShell Policy Schema
            v1. Every toggle and field is configurable via WebUI, API, MCP, and CLI.
          </p>
        </div>
        <button
          type="button"
          className="btn-secondary"
          onClick={handleReset}
          disabled={resetMutation.isPending}
        >
          {resetMutation.isPending ? 'Resetting...' : 'Reset to Base Defaults'}
        </button>
      </div>

      {(loadError || formError) && (
        <div className="alert alert-error" role="alert">
          <strong>Error:</strong> {formError || loadError.message}
        </div>
      )}

      {statusMessage && (
        <div className="alert alert-success" role="status">
          <strong>Success:</strong> {statusMessage}
        </div>
      )}

      <form onSubmit={handleSave} className="openshell-form">
        <section className="openshell-card">
          <h3>Gateway &amp; Auth (gateway.toml v2)</h3>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-enabled">
              <input
                id="openshell-enabled"
                type="checkbox"
                checked={form.enabled}
                onChange={(e) => setForm({ ...form, enabled: e.target.checked })}
              />
              Enable OpenShell Server for this organization
            </label>
            <label className="checkbox-label" htmlFor="openshell-allow-unauth">
              <input
                id="openshell-allow-unauth"
                type="checkbox"
                checked={form.allow_unauthenticated_users}
                onChange={(e) =>
                  setForm({ ...form, allow_unauthenticated_users: e.target.checked })
                }
              />
              Allow unauthenticated users (local loopback dev ONLY)
            </label>
            <label className="checkbox-label" htmlFor="openshell-policy-prover">
              <input
                id="openshell-policy-prover"
                type="checkbox"
                checked={form.policy_prover_enabled}
                onChange={(e) => setForm({ ...form, policy_prover_enabled: e.target.checked })}
              />
              Enable OpenShell Policy Prover
            </label>
            <label className="checkbox-label" htmlFor="openshell-enforce-proxy">
              <input
                id="openshell-enforce-proxy"
                type="checkbox"
                checked={form.enforce_waddleai_proxy}
                onChange={(e) => setForm({ ...form, enforce_waddleai_proxy: e.target.checked })}
              />
              Route all sandbox inference through WaddleAI Proxy
            </label>
            <label className="checkbox-label" htmlFor="openshell-client-bootstrap">
              <input
                id="openshell-client-bootstrap"
                type="checkbox"
                checked={form.client_bootstrap_enabled}
                onChange={(e) => setForm({ ...form, client_bootstrap_enabled: e.target.checked })}
              />
              Allow penguind / CLI client bootstrap
            </label>
          </div>

          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-gateway-url">Gateway URL</label>
              <input
                id="openshell-gateway-url"
                type="text"
                value={form.gateway_url}
                onChange={(e) => setForm({ ...form, gateway_url: e.target.value })}
                placeholder={config?.bundled_gateway_url || 'http://waddleai-openshell:17670'}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-policy-name">Policy Name</label>
              <input
                id="openshell-policy-name"
                type="text"
                value={form.policy_name}
                onChange={(e) => setForm({ ...form, policy_name: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-compute-driver">Gateway Compute Driver</label>
              <select
                id="openshell-compute-driver"
                value={form.compute_driver}
                onChange={(e) => setForm({ ...form, compute_driver: e.target.value })}
              >
                <option value="vm">MicroVM (vm)</option>
                <option value="kata-clh">Kata Cloud Hypervisor (kata-clh)</option>
                <option value="podman">Rootless Podman (podman)</option>
                <option value="docker">Docker (docker)</option>
              </select>
            </div>
          </div>

          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-max-sandboxes">Max Sandboxes per Tenant</label>
              <input
                id="openshell-max-sandboxes"
                type="number"
                min="1"
                max="1024"
                value={form.max_sandboxes_per_tenant}
                onChange={(e) =>
                  setForm({ ...form, max_sandboxes_per_tenant: Number(e.target.value) })
                }
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-idle-timeout">Idle Timeout (seconds)</label>
              <input
                id="openshell-idle-timeout"
                type="number"
                min="60"
                max="86400"
                value={form.sandbox_idle_timeout_seconds}
                onChange={(e) =>
                  setForm({ ...form, sandbox_idle_timeout_seconds: Number(e.target.value) })
                }
              />
            </div>
          </div>
        </section>

        <section className="openshell-card">
          <h3>Compute &amp; VM Driver Resources</h3>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-rootfs-immutable">
              <input
                id="openshell-rootfs-immutable"
                type="checkbox"
                checked={form.compute.rootfs_immutable}
                onChange={(e) => updateSection('compute', { rootfs_immutable: e.target.checked })}
              />
              Immutable rootfs
            </label>
            <label className="checkbox-label" htmlFor="openshell-rootfs-ephemeral">
              <input
                id="openshell-rootfs-ephemeral"
                type="checkbox"
                checked={form.compute.rootfs_ephemeral_overlay}
                onChange={(e) =>
                  updateSection('compute', { rootfs_ephemeral_overlay: e.target.checked })
                }
              />
              Ephemeral overlay disk
            </label>
            <label className="checkbox-label" htmlFor="openshell-enable-bind-mounts">
              <input
                id="openshell-enable-bind-mounts"
                type="checkbox"
                checked={form.compute.enable_bind_mounts}
                onChange={(e) => updateSection('compute', { enable_bind_mounts: e.target.checked })}
              />
              Enable bind mounts
            </label>
            <label className="checkbox-label" htmlFor="openshell-allow-driver-config">
              <input
                id="openshell-allow-driver-config"
                type="checkbox"
                checked={form.compute.allow_driver_config}
                onChange={(e) =>
                  updateSection('compute', { allow_driver_config: e.target.checked })
                }
              />
              Allow driver config overrides
            </label>
            <label className="checkbox-label" htmlFor="openshell-resource-admission">
              <input
                id="openshell-resource-admission"
                type="checkbox"
                checked={form.compute.resource_admission_enabled}
                onChange={(e) =>
                  updateSection('compute', { resource_admission_enabled: e.target.checked })
                }
              />
              Enable VM resource admission controller
            </label>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-policy-driver">Policy Compute Driver</label>
              <select
                id="openshell-policy-driver"
                value={form.compute.driver}
                onChange={(e) => updateSection('compute', { driver: e.target.value })}
              >
                <option value="openshell-driver-vm">openshell-driver-vm</option>
                <option value="kata-clh">kata-clh</option>
                <option value="podman">podman</option>
                <option value="docker">docker</option>
              </select>
            </div>
            <div className="form-group">
              <label htmlFor="openshell-vcpus">vCPUs</label>
              <input
                id="openshell-vcpus"
                type="number"
                min="1"
                max="128"
                value={form.compute.vcpus}
                onChange={(e) => updateSection('compute', { vcpus: Number(e.target.value) })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-memory-mib">Memory (MiB)</label>
              <input
                id="openshell-memory-mib"
                type="number"
                min="512"
                max="524288"
                value={form.compute.memory_mib}
                onChange={(e) => updateSection('compute', { memory_mib: Number(e.target.value) })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-overlay-disk">Overlay Disk (GiB)</label>
              <input
                id="openshell-overlay-disk"
                type="number"
                min="1"
                max="2048"
                value={form.compute.overlay_disk_gib}
                onChange={(e) =>
                  updateSection('compute', { overlay_disk_gib: Number(e.target.value) })
                }
              />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-sandbox-uid">Sandbox UID</label>
              <input
                id="openshell-sandbox-uid"
                type="number"
                min="1"
                max="65535"
                value={form.compute.sandbox_uid}
                onChange={(e) => updateSection('compute', { sandbox_uid: Number(e.target.value) })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-sandbox-gid">Sandbox GID</label>
              <input
                id="openshell-sandbox-gid"
                type="number"
                min="1"
                max="65535"
                value={form.compute.sandbox_gid}
                onChange={(e) => updateSection('compute', { sandbox_gid: Number(e.target.value) })}
              />
            </div>
          </div>
        </section>

        <section className="openshell-card">
          <h3>Network Egress Policy</h3>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-default-egress">Default Egress</label>
              <select
                id="openshell-default-egress"
                value={form.network.default_egress}
                onChange={(e) => updateSection('network', { default_egress: e.target.value })}
              >
                <option value="deny">Deny (Strict Default-Deny)</option>
                <option value="allow">Allow</option>
              </select>
            </div>
            <div className="form-group">
              <label
                className="checkbox-label"
                htmlFor="openshell-audit-blocked"
                style={{ marginTop: '1.75rem' }}
              >
                <input
                  id="openshell-audit-blocked"
                  type="checkbox"
                  checked={form.network.audit_blocked}
                  onChange={(e) => updateSection('network', { audit_blocked: e.target.checked })}
                />
                Audit blocked egress attempts
              </label>
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-deny-cidrs">Deny CIDRs (one per line)</label>
              <textarea
                id="openshell-deny-cidrs"
                className="code-textarea"
                rows={4}
                value={form.network.deny_cidrs_text}
                onChange={(e) => updateSection('network', { deny_cidrs_text: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-allow-domains">Allow Domains (one per line)</label>
              <textarea
                id="openshell-allow-domains"
                className="code-textarea"
                rows={6}
                value={form.network.allow_domains_text}
                onChange={(e) => updateSection('network', { allow_domains_text: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-local-proxies">Local Proxies (name=host:port)</label>
              <textarea
                id="openshell-local-proxies"
                className="code-textarea"
                rows={4}
                value={form.network.allow_local_proxies_text}
                onChange={(e) =>
                  updateSection('network', { allow_local_proxies_text: e.target.value })
                }
                placeholder="ollama=127.0.0.1:11434"
              />
            </div>
          </div>
        </section>

        <section className="openshell-card">
          <h3>Safe Fetch &amp; SearXNG</h3>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-safe-fetch-enabled">
              <input
                id="openshell-safe-fetch-enabled"
                type="checkbox"
                checked={form.safe_fetch.enabled}
                onChange={(e) => updateSection('safe_fetch', { enabled: e.target.checked })}
              />
              Enable Safe Fetch proxy
            </label>
            <label className="checkbox-label" htmlFor="openshell-safe-fetch-dnsbl">
              <input
                id="openshell-safe-fetch-dnsbl"
                type="checkbox"
                checked={form.safe_fetch.dnsbl_enabled}
                onChange={(e) => updateSection('safe_fetch', { dnsbl_enabled: e.target.checked })}
              />
              Enable DNSBL filtering
            </label>
            <label className="checkbox-label" htmlFor="openshell-safe-fetch-cf-malware">
              <input
                id="openshell-safe-fetch-cf-malware"
                type="checkbox"
                checked={form.safe_fetch.cloudflare_malware_dns}
                onChange={(e) =>
                  updateSection('safe_fetch', { cloudflare_malware_dns: e.target.checked })
                }
              />
              Use Cloudflare Malware DNS
            </label>
            <label className="checkbox-label" htmlFor="openshell-safe-fetch-urlhaus">
              <input
                id="openshell-safe-fetch-urlhaus"
                type="checkbox"
                checked={form.safe_fetch.urlhaus_enabled}
                onChange={(e) => updateSection('safe_fetch', { urlhaus_enabled: e.target.checked })}
              />
              Enable URLhaus blocklist
            </label>
            <label className="checkbox-label" htmlFor="openshell-safe-fetch-sanitize">
              <input
                id="openshell-safe-fetch-sanitize"
                type="checkbox"
                checked={form.safe_fetch.sanitize_prompt_injections}
                onChange={(e) =>
                  updateSection('safe_fetch', { sanitize_prompt_injections: e.target.checked })
                }
              />
              Sanitize prompt injections in fetched content
            </label>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-searxng-url">SearXNG URL</label>
              <input
                id="openshell-searxng-url"
                type="text"
                value={form.safe_fetch.searxng_url}
                onChange={(e) => updateSection('safe_fetch', { searxng_url: e.target.value })}
                placeholder="http://127.0.0.1:18888"
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-safe-fetch-max-bytes">Max Response Bytes</label>
              <input
                id="openshell-safe-fetch-max-bytes"
                type="number"
                min="1024"
                max="52428800"
                value={form.safe_fetch.max_bytes}
                onChange={(e) =>
                  updateSection('safe_fetch', { max_bytes: Number(e.target.value) })
                }
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-safe-fetch-timeout">Timeout (seconds)</label>
              <input
                id="openshell-safe-fetch-timeout"
                type="number"
                min="1"
                max="120"
                value={form.safe_fetch.timeout_seconds}
                onChange={(e) =>
                  updateSection('safe_fetch', { timeout_seconds: Number(e.target.value) })
                }
              />
            </div>
          </div>
          <div className="form-group">
            <label htmlFor="openshell-safe-fetch-deny-domains">
              Safe Fetch Deny Domains (one per line)
            </label>
            <textarea
              id="openshell-safe-fetch-deny-domains"
              className="code-textarea"
              rows={3}
              value={form.safe_fetch.deny_domains_text}
              onChange={(e) => updateSection('safe_fetch', { deny_domains_text: e.target.value })}
              placeholder="localhost"
            />
          </div>
        </section>

        <section className="openshell-card">
          <h3>Sandbox Runtime &amp; Agent CLIs</h3>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-ephemeral-no-keep">
              <input
                id="openshell-ephemeral-no-keep"
                type="checkbox"
                checked={form.sandbox_runtime.ephemeral_no_keep}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { ephemeral_no_keep: e.target.checked })
                }
              />
              Ephemeral sandboxes (no-keep)
            </label>
            <label className="checkbox-label" htmlFor="openshell-vm-local-keyring">
              <input
                id="openshell-vm-local-keyring"
                type="checkbox"
                checked={form.sandbox_runtime.vm_local_keyring}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { vm_local_keyring: e.target.checked })
                }
              />
              Enable VM-local keyring
            </label>
            <label className="checkbox-label" htmlFor="openshell-agy-disable-terminal-sandbox">
              <input
                id="openshell-agy-disable-terminal-sandbox"
                type="checkbox"
                checked={form.sandbox_runtime.agy_disable_terminal_sandbox}
                onChange={(e) =>
                  updateSection('sandbox_runtime', {
                    agy_disable_terminal_sandbox: e.target.checked,
                  })
                }
              />
              Disable agy terminal sandbox (workaround #6522)
            </label>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-version">OpenShell Version</label>
              <input
                id="openshell-version"
                type="text"
                value={form.sandbox_runtime.openshell_version}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { openshell_version: e.target.value })
                }
                placeholder="0.1.0"
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-default-rootfs">Default Rootfs Path</label>
              <input
                id="openshell-default-rootfs"
                type="text"
                value={form.sandbox_runtime.default_rootfs_path}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { default_rootfs_path: e.target.value })
                }
                placeholder="/var/lib/openshell/rootfs"
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-max-bind-mounts">Max Bind Mounts</label>
              <input
                id="openshell-max-bind-mounts"
                type="number"
                min="0"
                max="128"
                value={form.sandbox_runtime.max_bind_mounts}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { max_bind_mounts: Number(e.target.value) })
                }
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-agy-color-scheme">agy Color Scheme</label>
              <input
                id="openshell-agy-color-scheme"
                type="text"
                value={form.sandbox_runtime.agy_color_scheme}
                onChange={(e) =>
                  updateSection('sandbox_runtime', { agy_color_scheme: e.target.value })
                }
              />
            </div>
          </div>
          <fieldset className="agent-fieldset">
            <legend>Enabled Agent CLIs</legend>
            <div className="toggle-grid">
              {AGENT_OPTIONS.map((agent) => (
                <label
                  key={agent}
                  className="checkbox-label"
                  htmlFor={`openshell-agent-${agent}`}
                >
                  <input
                    id={`openshell-agent-${agent}`}
                    type="checkbox"
                    checked={form.sandbox_runtime.enabled_agents.includes(agent)}
                    onChange={() => toggleEnabledAgent(agent)}
                  />
                  {agent}
                </label>
              ))}
            </div>
          </fieldset>
        </section>

        <section className="openshell-card">
          <h3>Credential Proxy Injection (Header Bindings Only)</h3>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-cred-mode">Injection Mode</label>
              <select
                id="openshell-cred-mode"
                value={form.credentials.mode}
                onChange={(e) => updateSection('credentials', { mode: e.target.value })}
              >
                <option value="proxy-inject">proxy-inject</option>
                <option value="disabled">disabled</option>
              </select>
            </div>
            <div className="form-group">
              <label htmlFor="openshell-cred-source">Credential Source</label>
              <select
                id="openshell-cred-source"
                value={form.credentials.source}
                onChange={(e) => updateSection('credentials', { source: e.target.value })}
              >
                <option value="system-keychain">system-keychain</option>
                <option value="waddleai-proxy">waddleai-proxy</option>
                <option value="vault">vault</option>
              </select>
            </div>
            <div className="form-group">
              <label htmlFor="openshell-keychain-service">Keychain Service</label>
              <input
                id="openshell-keychain-service"
                type="text"
                value={form.credentials.keychain_service}
                onChange={(e) =>
                  updateSection('credentials', { keychain_service: e.target.value })
                }
              />
            </div>
          </div>
          <div className="form-group">
            <label className="checkbox-label" htmlFor="openshell-allow-env-secrets">
              <input
                id="openshell-allow-env-secrets"
                type="checkbox"
                checked={form.credentials.allow_sandbox_env_secrets}
                onChange={(e) =>
                  updateSection('credentials', { allow_sandbox_env_secrets: e.target.checked })
                }
              />
              Allow raw secrets in sandbox environment variables (NOT recommended)
            </label>
          </div>

          <div className="credential-bindings">
            {form.credentials.keys.map((row, idx) => (
              <div key={idx} className="binding-row">
                <input
                  aria-label={`Credential name ${idx + 1}`}
                  placeholder="ENV_VAR_NAME"
                  value={row.name}
                  onChange={(e) => updateCredentialKey(idx, 'name', e.target.value)}
                />
                <input
                  aria-label={`Target domain ${idx + 1}`}
                  placeholder="api.example.com"
                  value={row.target_domain}
                  onChange={(e) => updateCredentialKey(idx, 'target_domain', e.target.value)}
                />
                <input
                  aria-label={`Header ${idx + 1}`}
                  placeholder="Authorization"
                  value={row.header}
                  onChange={(e) => updateCredentialKey(idx, 'header', e.target.value)}
                />
                <input
                  aria-label={`Prefix ${idx + 1}`}
                  placeholder="Bearer "
                  value={row.prefix}
                  onChange={(e) => updateCredentialKey(idx, 'prefix', e.target.value)}
                />
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => removeCredentialKey(idx)}
                >
                  Remove
                </button>
              </div>
            ))}
            <button type="button" className="btn-secondary" onClick={addCredentialKey}>
              + Add Credential Binding
            </button>
          </div>
        </section>

        <section className="openshell-card">
          <h3>Filesystem, Landlock &amp; Execution Boundaries</h3>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-workspace-rw">
              <input
                id="openshell-workspace-rw"
                type="checkbox"
                checked={form.filesystem.workspace_rw}
                onChange={(e) => updateSection('filesystem', { workspace_rw: e.target.checked })}
              />
              Mount project workspace read-write (workspace_rw)
            </label>
            <label className="checkbox-label" htmlFor="openshell-include-workdir">
              <input
                id="openshell-include-workdir"
                type="checkbox"
                checked={form.filesystem.include_workdir}
                onChange={(e) => updateSection('filesystem', { include_workdir: e.target.checked })}
              />
              Include workdir in read_write (include_workdir)
            </label>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-landlock-compat">Landlock Compatibility</label>
              <select
                id="openshell-landlock-compat"
                value={form.landlock.compatibility}
                onChange={(e) => updateSection('landlock', { compatibility: e.target.value })}
              >
                <option value="best_effort">best_effort</option>
                <option value="hard_requirement">hard_requirement</option>
                <option value="disabled">disabled</option>
              </select>
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-fs-read-only">Read-Only Paths (one per line)</label>
              <textarea
                id="openshell-fs-read-only"
                className="code-textarea"
                rows={4}
                value={form.filesystem.read_only_text}
                onChange={(e) => updateSection('filesystem', { read_only_text: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-fs-read-write">Read-Write Paths (one per line)</label>
              <textarea
                id="openshell-fs-read-write"
                className="code-textarea"
                rows={4}
                value={form.filesystem.read_write_text}
                onChange={(e) => updateSection('filesystem', { read_write_text: e.target.value })}
              />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-deny-paths">Deny Host Paths (one per line)</label>
              <textarea
                id="openshell-deny-paths"
                className="code-textarea"
                rows={4}
                value={form.filesystem.deny_host_paths_text}
                onChange={(e) =>
                  updateSection('filesystem', { deny_host_paths_text: e.target.value })
                }
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-allowed-binaries">
                Allowed Binaries (absolute paths, optional)
              </label>
              <textarea
                id="openshell-allowed-binaries"
                className="code-textarea"
                rows={4}
                value={form.allowed_binaries_text}
                onChange={(e) => setForm({ ...form, allowed_binaries_text: e.target.value })}
                placeholder={'/usr/bin/git\n/usr/bin/python3'}
              />
            </div>
          </div>
          <div className="form-group">
            <div className="policy-yaml-header">
              <label htmlFor="openshell-custom-yaml">
                Custom Policy YAML Override (leave empty to auto-generate from fields above)
              </label>
              <button
                type="button"
                className="btn-secondary"
                onClick={handleLintPolicy}
                disabled={lintMutation.isPending}
              >
                {lintMutation.isPending ? 'Linting...' : 'Lint Policy YAML'}
              </button>
            </div>
            <textarea
              id="openshell-custom-yaml"
              className="code-textarea"
              rows={5}
              value={form.custom_policy_yaml}
              onChange={(e) => setForm({ ...form, custom_policy_yaml: e.target.value })}
            />
          </div>
          {lintError && (
            <div className="alert alert-error" role="alert">
              <strong>Policy Lint Error:</strong> {lintError}
            </div>
          )}
          {lintResult && lintResult.valid && (
            <div className="alert alert-success" role="status">
              <strong>Policy Lint Passed:</strong> Valid OpenShell Policy Schema v1 document.
            </div>
          )}
          {lintResult && !lintResult.valid && (
            <div className="alert alert-error" role="alert">
              <strong>Policy Lint Failed:</strong>
              <ul className="lint-error-list">
                {lintResult.errors.map((errMsg) => (
                  <li key={errMsg}>{errMsg}</li>
                ))}
              </ul>
            </div>
          )}
        </section>

        <section className="openshell-card">
          <h3>Display &amp; GUI Forwarding (Ubuntu 26.04 LTS Defaults)</h3>
          <p className="field-hint">
            Defaults target Ubuntu 26.04 LTS (Wayland <code>wayland-0</code>, XWayland{' '}
            <code>:0</code>, <code>/run/user/1000</code>). Other OSes or Linux distros may need
            different display/runtime socket values.
          </p>
          <div className="toggle-grid">
            <label className="checkbox-label" htmlFor="openshell-display-enabled">
              <input
                id="openshell-display-enabled"
                type="checkbox"
                checked={form.display.enabled}
                onChange={(e) => updateSection('display', { enabled: e.target.checked })}
              />
              Forward host display into sandbox
            </label>
            <label className="checkbox-label" htmlFor="openshell-disable-dbus-keyring">
              <input
                id="openshell-disable-dbus-keyring"
                type="checkbox"
                checked={form.display.disable_dbus_keyring_when_headless}
                onChange={(e) =>
                  updateSection('display', {
                    disable_dbus_keyring_when_headless: e.target.checked,
                  })
                }
              />
              Unset D-Bus keyring when headless (prevents gcr-prompter crash)
            </label>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label htmlFor="openshell-display-backend">Display Backend</label>
              <select
                id="openshell-display-backend"
                value={form.display.backend}
                onChange={(e) => updateSection('display', { backend: e.target.value })}
              >
                <option value="wayland">Wayland (Ubuntu 26.04 LTS default)</option>
                <option value="x11">X11</option>
                <option value="headless">Headless (no display)</option>
              </select>
            </div>
            <div className="form-group">
              <label htmlFor="openshell-wayland-display">WAYLAND_DISPLAY</label>
              <input
                id="openshell-wayland-display"
                type="text"
                value={form.display.wayland_display}
                onChange={(e) => updateSection('display', { wayland_display: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-x11-display">DISPLAY (X11 / XWayland)</label>
              <input
                id="openshell-x11-display"
                type="text"
                value={form.display.x11_display}
                onChange={(e) => updateSection('display', { x11_display: e.target.value })}
              />
            </div>
            <div className="form-group">
              <label htmlFor="openshell-xdg-runtime">XDG_RUNTIME_DIR</label>
              <input
                id="openshell-xdg-runtime"
                type="text"
                value={form.display.xdg_runtime_dir}
                onChange={(e) => updateSection('display', { xdg_runtime_dir: e.target.value })}
              />
            </div>
          </div>
        </section>

        <section className="openshell-card">
          <h3>Foundation v0.8 Bundles &amp; penguind Quick Launch</h3>
          {bundlesError && (
            <p className="field-hint" role="alert">
              Bundle status unavailable: {bundlesError.message}
            </p>
          )}
          {bundles.length > 0 ? (
            <div className="bundles-grid">
              {bundles.map((bundle) => (
                <div key={bundle.id} className="bundle-item">
                  <div className="bundle-item-header">
                    <strong>{bundle.id}</strong>
                    <span
                      className={
                        bundle.enabled ? 'bundle-badge bundle-enabled' : 'bundle-badge bundle-disabled'
                      }
                    >
                      {bundle.enabled ? 'Enabled' : 'Disabled'}
                    </span>
                  </div>
                  <div className="bundle-meta">
                    <span>
                      Kind: <code>{bundle.kind}</code>
                    </span>
                    <span>
                      Flag: <code>{bundle.feature_flag}</code>
                    </span>
                    <span>
                      WIT: <code>{bundle.wit_package}</code>
                    </span>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            !bundlesError && (
              <p className="field-hint">No OpenShell Foundation bundles reported by the server.</p>
            )
          )}
          <div className="quick-launch-list">
            <p className="field-hint">
              Launch sandboxes via <code>penguind</code> (replaces legacy{' '}
              <code>openshell-wrap-*</code> / <code>os-*</code> scripts):
            </p>
            {PENGUIND_COMMANDS.map(({ agent, command }) => (
              <div key={agent} className="quick-launch-row">
                <code>{command}</code>
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={() => handleCopyCommand(agent, command)}
                >
                  {copiedAgent === agent ? `Copied ${agent}` : `Copy ${agent}`}
                </button>
              </div>
            ))}
          </div>
        </section>

        <section className="openshell-card">
          <h3>Rendered Config &amp; Client Bootstrap Preview</h3>
          <div className="preview-tabs">
            <button
              type="button"
              className={previewTab === 'gateway' ? 'tab-active' : ''}
              onClick={() => setPreviewTab('gateway')}
            >
              gateway.toml
            </button>
            <button
              type="button"
              className={previewTab === 'policy' ? 'tab-active' : ''}
              onClick={() => setPreviewTab('policy')}
            >
              agent-policy.yaml
            </button>
            <button
              type="button"
              className={previewTab === 'client' ? 'tab-active' : ''}
              onClick={() => setPreviewTab('client')}
            >
              penguind Profile
            </button>
          </div>
          <div className="client-profile-preview">
            {previewTab === 'gateway' && <pre>{config?.gateway_toml || ''}</pre>}
            {previewTab === 'policy' && <pre>{config?.agent_policy_yaml || ''}</pre>}
            {previewTab === 'client' && (
              <>
                {clientProfile && (
                  <div className="preview-meta">
                    <span>
                      <strong>SPIFFE ID:</strong> <code>{clientProfile.spiffe_id}</code>
                    </span>
                    <span>
                      <strong>Gateway:</strong> <code>{clientProfile.gateway_url}</code>
                    </span>
                  </div>
                )}
                <pre>{JSON.stringify(clientProfile || {}, null, 2)}</pre>
              </>
            )}
          </div>
        </section>

        <div className="form-actions">
          <button type="submit" className="btn-primary" disabled={updateMutation.isPending}>
            {updateMutation.isPending ? 'Saving...' : 'Save OpenShell Configuration'}
          </button>
        </div>
      </form>
    </div>
  );
}

export default OpenShell;
