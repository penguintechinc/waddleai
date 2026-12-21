import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import OpenShell from '../pages/OpenShell';
import {
  useOpenShellEnabled,
  useOpenShellClientProfile,
  useOpenShellBundles,
} from '../hooks/useOpenShell';

vi.mock('../pages/OpenShell.css', () => ({}));
vi.mock('axios');
import axios from 'axios';

const mockConfig = {
  public_id: '11111111-1111-4111-8111-111111111111',
  bundled_gateway_url: 'http://waddleai-openshell:17670',
  configured: true,
  enabled: true,
  gateway_url: 'http://waddleai-openshell:17670',
  policy_name: 'penguintech-agent-default',
  schema_version: 2,
  policy_version: '1',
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
    deny_cidrs: ['169.254.169.254/32'],
    allow_domains: ['*.penguintech.cloud', 'api.github.com'],
    allow_local_proxies: [{ name: 'ollama', target: '127.0.0.1:11434' }],
  },
  credentials: {
    mode: 'proxy-inject',
    allow_sandbox_env_secrets: false,
    source: 'system-keychain',
    keychain_service: 'penguintech-openshell',
    keys: [
      {
        name: 'ANTHROPIC_API_KEY',
        target_domain: 'api.anthropic.com',
        header: 'x-api-key',
        prefix: '',
      },
    ],
  },
  filesystem: {
    workspace_rw: true,
    include_workdir: true,
    read_only: ['/usr', '/etc'],
    read_write: ['/tmp', '/dev/pts'],
    deny_host_paths: ['~/.ssh'],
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
    deny_domains: ['localhost'],
  },
  sandbox_runtime: {
    openshell_version: '0.1.0',
    default_rootfs_path: '/var/lib/openshell/rootfs',
    ephemeral_no_keep: true,
    max_bind_mounts: 16,
    vm_local_keyring: true,
    agy_disable_terminal_sandbox: false,
    agy_color_scheme: 'dark',
    enabled_agents: ['claude', 'codex', 'agy', 'opencode'],
  },
  display: {
    enabled: false,
    backend: 'wayland',
    wayland_display: 'wayland-0',
    x11_display: ':0',
    xdg_runtime_dir: '/run/user/1000',
    disable_dbus_keyring_when_headless: true,
  },
  allowed_binaries: ['/usr/bin/git'],
  custom_policy_yaml: '',
  gateway_toml: '[openshell]\nversion = 2\n',
  agent_policy_yaml: 'version: 1\nlandlock:\n  compatibility: best_effort\n',
  updated_at: '2026-12-09T12:00:00',
};

const mockProfile = {
  public_id: mockConfig.public_id,
  enabled: true,
  gateway_url: mockConfig.gateway_url,
  spiffe_id: 'spiffe://penguintech.io/alpha/waddleai-openshell',
  policy_name: 'penguintech-agent-default',
  compute_driver: 'vm',
  enforce_waddleai_proxy: true,
  gateway_toml: mockConfig.gateway_toml,
  agent_policy_yaml: mockConfig.agent_policy_yaml,
};

const mockBundles = {
  openshell_flag_enabled: true,
  bundles: [
    {
      id: 'openshell-service',
      kind: 'service',
      target: 'svc-openshell',
      wit_package: 'penguin:openshell-service@1.0.0',
      feature_flag: 'waddleai.service.openshell',
      enabled: true,
    },
    {
      id: 'openshell-app',
      kind: 'app',
      target: 'svc-openshell',
      wit_package: 'penguin:openshell-app@1.0.0',
      feature_flag: 'waddleai.app.openshell',
      enabled: false,
    },
  ],
};

function renderWithQuery(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
}

describe('OpenShell page', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') return Promise.resolve({ data: mockConfig });
      if (path === '/api/v1/openshell/client-profile') return Promise.resolve({ data: mockProfile });
      if (path === '/api/v1/openshell/bundles') return Promise.resolve({ data: mockBundles });
      return Promise.reject(new Error(`unexpected path ${path}`));
    });
    axios.put.mockResolvedValue({ data: mockConfig });
    axios.post.mockImplementation((path) => {
      if (path === '/api/v1/openshell/policy/lint') {
        return Promise.resolve({ data: { valid: true, errors: [] } });
      }
      return Promise.resolve({ data: mockConfig });
    });
  });

  it('renders loading state initially', () => {
    axios.get.mockReturnValue(new Promise(() => {}));
    renderWithQuery(<OpenShell />);
    expect(screen.getByText('Loading OpenShell configuration...')).toBeInTheDocument();
  });

  it('renders load error alert when config fetch fails', async () => {
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') {
        return Promise.reject({ response: { data: { error: 'Config unavailable' } } });
      }
      return Promise.resolve({ data: {} });
    });
    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Config unavailable');
    });
  });

  it('loads all config sections, bundles, penguind commands, and preview tabs', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(global.navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByText('OpenShell Server & Sandboxes')).toBeInTheDocument();
    });
    expect(screen.getByDisplayValue('http://waddleai-openshell:17670')).toBeInTheDocument();
    expect(screen.getByDisplayValue('penguintech-agent-default')).toBeInTheDocument();
    expect(screen.getByDisplayValue('8192')).toBeInTheDocument();
    expect(screen.getByDisplayValue('http://127.0.0.1:18888')).toBeInTheDocument();
    expect(screen.getAllByText(/Ubuntu 26\.04 LTS/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/version = 2/)).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText('openshell-service')).toBeInTheDocument();
      expect(screen.getByText('openshell-app')).toBeInTheDocument();
    });
    expect(screen.getByText('Enabled')).toBeInTheDocument();
    expect(screen.getByText('Disabled')).toBeInTheDocument();
    expect(screen.getByText('penguind waddleai sandbox --claude')).toBeInTheDocument();
    expect(screen.getByText('penguind waddleai sandbox --opencode')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Copy claude' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Copied claude' })).toBeInTheDocument();
    });
    expect(writeText).toHaveBeenCalledWith('penguind waddleai sandbox --claude');

    fireEvent.click(screen.getByRole('button', { name: 'agent-policy.yaml' }));
    expect(screen.getByText(/compatibility: best_effort/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'penguind Profile' }));
    await waitFor(() => {
      expect(
        screen.getAllByText(/spiffe:\/\/penguintech\.io\/alpha\/waddleai-openshell/).length,
      ).toBeGreaterThanOrEqual(1);
    });
  });

  it('shows Policy Lint pass and failure results inline', async () => {
    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Lint Policy YAML' })).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText(/Custom Policy YAML Override/), {
      target: { value: 'version: 1\nlandlock:\n  compatibility: best_effort\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(screen.getByText(/Policy Lint Passed/i)).toBeInTheDocument();
    });
    expect(axios.post).toHaveBeenCalledWith('/api/v1/openshell/policy/lint', {
      policy_yaml: 'version: 1\nlandlock:\n  compatibility: best_effort',
    });

    axios.post.mockResolvedValueOnce({
      data: {
        valid: false,
        errors: ['top-level name is forbidden', 'version must be integer 1'],
      },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(screen.getByText(/Policy Lint Failed/i)).toBeInTheDocument();
    });
    expect(screen.getByText('top-level name is forbidden')).toBeInTheDocument();
    expect(screen.getByText('version must be integer 1')).toBeInTheDocument();

    axios.post.mockRejectedValueOnce({ response: { data: { error: 'Lint endpoint error' } } });
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(screen.getByText(/Lint endpoint error/)).toBeInTheDocument();
    });
  });

  it('submits updated nested configuration including new experiments sections', async () => {
    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByLabelText('vCPUs')).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText('vCPUs'), { target: { value: '8' } });
    fireEvent.change(screen.getByLabelText('Sandbox UID'), { target: { value: '1001' } });
    fireEvent.click(screen.getByLabelText('Enable VM resource admission controller'));
    fireEvent.change(screen.getByLabelText('Landlock Compatibility'), {
      target: { value: 'hard_requirement' },
    });
    fireEvent.change(screen.getByLabelText('Read-Write Paths (one per line)'), {
      target: { value: '/tmp\n/dev/pts\n/workspace/.git-common' },
    });
    fireEvent.change(screen.getByLabelText('SearXNG URL'), {
      target: { value: 'http://127.0.0.1:19999' },
    });
    fireEvent.click(screen.getByLabelText('Enable URLhaus blocklist'));
    fireEvent.click(screen.getByLabelText('Disable agy terminal sandbox (workaround #6522)'));
    fireEvent.click(screen.getByLabelText('opencode'));
    fireEvent.change(screen.getByLabelText('Safe Fetch Deny Domains (one per line)'), {
      target: { value: 'localhost\n127.0.0.1' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'Save OpenShell Configuration' }));

    await waitFor(() => {
      expect(axios.put).toHaveBeenCalledWith(
        '/api/v1/openshell/config',
        expect.objectContaining({
          compute_driver: 'vm',
          compute: expect.objectContaining({
            vcpus: 8,
            memory_mib: 8192,
            enable_bind_mounts: true,
            allow_driver_config: true,
            sandbox_uid: 1001,
            sandbox_gid: 1000,
            resource_admission_enabled: true,
          }),
          network: expect.objectContaining({ default_egress: 'deny' }),
          credentials: expect.objectContaining({ mode: 'proxy-inject' }),
          filesystem: expect.objectContaining({
            workspace_rw: true,
            include_workdir: true,
            read_only: ['/usr', '/etc'],
            read_write: ['/tmp', '/dev/pts', '/workspace/.git-common'],
          }),
          landlock: { compatibility: 'hard_requirement' },
          safe_fetch: expect.objectContaining({
            enabled: true,
            searxng_url: 'http://127.0.0.1:19999',
            urlhaus_enabled: false,
            deny_domains: ['localhost', '127.0.0.1'],
          }),
          sandbox_runtime: expect.objectContaining({
            agy_disable_terminal_sandbox: true,
            enabled_agents: ['claude', 'codex', 'agy'],
          }),
        }),
      );
    });
    expect(screen.getByText(/saved successfully/i)).toBeInTheDocument();
  });

  it('adds and removes credential bindings and handles save/reset errors', async () => {
    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: '+ Add Credential Binding' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: '+ Add Credential Binding' }));
    fireEvent.change(screen.getByLabelText('Credential name 2'), {
      target: { value: 'OPENAI_API_KEY' },
    });
    fireEvent.change(screen.getByLabelText('Target domain 2'), {
      target: { value: 'api.openai.com' },
    });
    fireEvent.click(screen.getAllByRole('button', { name: 'Remove' })[0]);

    axios.put.mockRejectedValueOnce({ response: { data: { error: 'Save denied' } } });
    fireEvent.click(screen.getByRole('button', { name: 'Save OpenShell Configuration' }));
    await waitFor(() => {
      expect(screen.getByText(/Save denied/)).toBeInTheDocument();
    });

    axios.post.mockRejectedValueOnce({ response: { data: { error: 'Reset denied' } } });
    fireEvent.click(screen.getByRole('button', { name: 'Reset to Base Defaults' }));
    await waitFor(() => {
      expect(screen.getByText(/Reset denied/)).toBeInTheDocument();
    });
  });

  it('handles unavailable bundles endpoint and resets configuration to base defaults', async () => {
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') return Promise.resolve({ data: mockConfig });
      if (path === '/api/v1/openshell/client-profile') return Promise.resolve({ data: mockProfile });
      if (path === '/api/v1/openshell/bundles') {
        return Promise.reject({ response: { data: { error: 'Bundles disabled' } } });
      }
      return Promise.reject(new Error(`unexpected path ${path}`));
    });

    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByText(/Bundle status unavailable: Bundles disabled/)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Reset to Base Defaults' }));
    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledWith('/api/v1/openshell/config/reset');
    });
    expect(screen.getByText(/reset to PenguinTech base defaults/i)).toBeInTheDocument();
  });

  it('covers root/section form bindings, empty lint, empty bundles, and clipboard failure', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'));
    Object.defineProperty(global.navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') return Promise.resolve({ data: mockConfig });
      if (path === '/api/v1/openshell/client-profile') return Promise.resolve({ data: mockProfile });
      if (path === '/api/v1/openshell/bundles') {
        return Promise.resolve({ data: { openshell_flag_enabled: true, bundles: [] } });
      }
      return Promise.reject(new Error(`unexpected path ${path}`));
    });

    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(
        screen.getByText('No OpenShell Foundation bundles reported by the server.'),
      ).toBeInTheDocument();
    });

    // Empty custom policy YAML sends {} to /policy/lint.
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledWith('/api/v1/openshell/policy/lint', {});
    });

    // Exercise bindRoot (checked, value, number), bindSection, bindCredential, and parseLocalProxies.
    fireEvent.click(screen.getByLabelText('Enable OpenShell Server for this organization'));
    fireEvent.change(screen.getByLabelText('Gateway URL'), {
      target: { value: 'https://gw.example.internal:17670' },
    });
    fireEvent.change(screen.getByLabelText('Max Sandboxes per Tenant'), {
      target: { value: '32' },
    });
    fireEvent.change(screen.getByLabelText('Local Proxies (name=host:port)'), {
      target: { value: 'ollama=127.0.0.1:11434\nmalformed-line-without-equals' },
    });
    fireEvent.change(screen.getByLabelText('Header 1'), {
      target: { value: 'Authorization' },
    });
    fireEvent.change(screen.getByLabelText('Prefix 1'), {
      target: { value: 'Bearer ' },
    });
    // Re-add an agent CLI to cover the add branch of toggleEnabledAgent.
    fireEvent.click(screen.getByLabelText('opencode'));
    fireEvent.click(screen.getByLabelText('opencode'));

    // Clipboard rejection is handled gracefully.
    fireEvent.click(screen.getByRole('button', { name: 'Copy codex' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Copied codex' })).toBeInTheDocument();
    });

    // Switch preview tabs and back to gateway.toml.
    fireEvent.click(screen.getByRole('button', { name: 'agent-policy.yaml' }));
    expect(screen.getByText(/compatibility: best_effort/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'gateway.toml' }));
    expect(screen.getByText(/version = 2/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Save OpenShell Configuration' }));
    await waitFor(() => {
      expect(axios.put).toHaveBeenCalledWith(
        '/api/v1/openshell/config',
        expect.objectContaining({
          enabled: false,
          gateway_url: 'https://gw.example.internal:17670',
          max_sandboxes_per_tenant: 32,
          network: expect.objectContaining({
            allow_local_proxies: [{ name: 'ollama', target: '127.0.0.1:11434' }],
          }),
          credentials: expect.objectContaining({
            keys: [
              {
                name: 'ANTHROPIC_API_KEY',
                target_domain: 'api.anthropic.com',
                header: 'Authorization',
                prefix: 'Bearer ',
              },
            ],
          }),
        }),
      );
    });
  });

  it('shows fallback Request failed error when axios rejects without response payload', async () => {
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') return Promise.reject(new Error('network down'));
      return Promise.resolve({ data: {} });
    });
    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Request failed');
    });
  });

  it('populates base defaults for a sparse config without clipboard or bundles', async () => {
    Object.defineProperty(global.navigator, 'clipboard', {
      value: undefined,
      configurable: true,
    });
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') return Promise.resolve({ data: {} });
      if (path === '/api/v1/openshell/bundles') return Promise.resolve({ data: {} });
      return Promise.reject(new Error(`unexpected path ${path}`));
    });

    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(
        screen.getByText('No OpenShell Foundation bundles reported by the server.'),
      ).toBeInTheDocument();
    });

    expect(screen.getByLabelText('Gateway URL')).toHaveDisplayValue('');
    expect(screen.getByLabelText('Gateway URL')).toHaveAttribute(
      'placeholder',
      'http://waddleai-openshell:17670',
    );
    expect(screen.getByLabelText('vCPUs')).toHaveDisplayValue('4');
    expect(screen.getByLabelText('Memory (MiB)')).toHaveDisplayValue('8192');
    expect(screen.getByLabelText('SearXNG URL')).toHaveDisplayValue('http://127.0.0.1:18888');
    expect(axios.get).not.toHaveBeenCalledWith('/api/v1/openshell/client-profile');

    fireEvent.click(screen.getByRole('button', { name: 'Copy claude' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Copied claude' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'agent-policy.yaml' }));
    fireEvent.click(screen.getByRole('button', { name: 'penguind Profile' }));
    expect(screen.queryByText(/SPIFFE ID:/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'gateway.toml' }));

    fireEvent.click(screen.getByRole('button', { name: 'Save OpenShell Configuration' }));
    await waitFor(() => {
      expect(axios.put).toHaveBeenCalledWith(
        '/api/v1/openshell/config',
        expect.objectContaining({
          gateway_url: '',
          compute: expect.objectContaining({ vcpus: 4, memory_mib: 8192 }),
          credentials: expect.objectContaining({ keys: [] }),
          safe_fetch: expect.objectContaining({ searxng_url: 'http://127.0.0.1:18888' }),
        }),
      );
    });
  });

  it('uses bundled_gateway_url fallback and handles non-array lint errors and empty rejections', async () => {
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/config') {
        return Promise.resolve({
          data: {
            bundled_gateway_url: 'http://bundled:17670',
            credentials: { keys: [{}, { name: 'ONLY_NAME' }] },
          },
        });
      }
      if (path === '/api/v1/openshell/bundles') return Promise.resolve({ data: { bundles: [] } });
      return Promise.reject(new Error(`unexpected path ${path}`));
    });

    renderWithQuery(<OpenShell />);
    await waitFor(() => {
      expect(screen.getByLabelText('Gateway URL')).toHaveDisplayValue('http://bundled:17670');
    });

    axios.post.mockResolvedValueOnce({ data: { valid: false } });
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(screen.getByText(/Policy Lint Failed:/)).toBeInTheDocument();
    });

    axios.post.mockRejectedValueOnce({});
    fireEvent.click(screen.getByRole('button', { name: 'Lint Policy YAML' }));
    await waitFor(() => {
      expect(screen.getByText(/Policy Lint Error:/)).toBeInTheDocument();
    });
    expect(screen.getByText(/Request failed/)).toBeInTheDocument();

    axios.put.mockRejectedValueOnce({});
    fireEvent.click(screen.getByRole('button', { name: 'Save OpenShell Configuration' }));
    await waitFor(() => {
      expect(axios.put).toHaveBeenCalledWith(
        '/api/v1/openshell/config',
        expect.objectContaining({
          gateway_url: 'http://bundled:17670',
          credentials: expect.objectContaining({ keys: [] }),
        }),
      );
    });
    await waitFor(() => {
      expect(screen.getAllByText(/Request failed/).length).toBeGreaterThanOrEqual(2);
    });

    axios.post.mockRejectedValueOnce({});
    fireEvent.click(screen.getByRole('button', { name: 'Reset to Base Defaults' }));
    await waitFor(() => {
      expect(axios.post).toHaveBeenCalledWith('/api/v1/openshell/config/reset');
    });
    await waitFor(() => {
      expect(screen.getByText(/^Error:/).parentElement).toHaveTextContent('Request failed');
    });
  });
});

function DefaultHooksProbe() {
  const { data: profile } = useOpenShellClientProfile();
  const { data: bundles } = useOpenShellBundles();
  return (
    <div>
      <span data-testid="profile-spiffe">{profile?.spiffe_id || 'none'}</span>
      <span data-testid="bundles-count">{bundles?.bundles?.length ?? 'none'}</span>
    </div>
  );
}

describe('useOpenShell hook defaults', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('enables client profile and bundles queries by default when called with no args', async () => {
    axios.get.mockImplementation((path) => {
      if (path === '/api/v1/openshell/client-profile') {
        return Promise.resolve({ data: { spiffe_id: 'spiffe://penguintech.io/test' } });
      }
      if (path === '/api/v1/openshell/bundles') {
        return Promise.resolve({ data: { bundles: [{ id: 'openshell-service' }] } });
      }
      return Promise.reject(new Error(`unexpected path ${path}`));
    });
    renderWithQuery(<DefaultHooksProbe />);
    await waitFor(() => {
      expect(screen.getByTestId('profile-spiffe')).toHaveTextContent(
        'spiffe://penguintech.io/test',
      );
      expect(screen.getByTestId('bundles-count')).toHaveTextContent('1');
    });
    expect(axios.get).toHaveBeenCalledWith('/api/v1/openshell/client-profile');
    expect(axios.get).toHaveBeenCalledWith('/api/v1/openshell/bundles');
  });
});

function FlagProbe() {
  const enabled = useOpenShellEnabled();
  return <div data-testid="flag-state">{enabled ? 'on' : 'off'}</div>;
}

describe('useOpenShellEnabled', () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it('returns true when /api/v1/openshell/flags reports openshell=true', async () => {
    axios.get.mockResolvedValue({ data: { openshell: true } });
    renderWithQuery(<FlagProbe />);
    await waitFor(() => {
      expect(screen.getByTestId('flag-state')).toHaveTextContent('on');
    });
    expect(axios.get).toHaveBeenCalledWith('/api/v1/openshell/flags');
  });

  it('returns false when /api/v1/openshell/flags reports openshell=false', async () => {
    axios.get.mockResolvedValue({ data: { openshell: false } });
    renderWithQuery(<FlagProbe />);
    await waitFor(() => {
      expect(screen.getByTestId('flag-state')).toHaveTextContent('off');
    });
  });

  it('fails closed when /api/v1/openshell/flags rejects', async () => {
    axios.get.mockRejectedValue(new Error('offline'));
    renderWithQuery(<FlagProbe />);
    await waitFor(() => {
      expect(screen.getByTestId('flag-state')).toHaveTextContent('off');
    });
  });
});
