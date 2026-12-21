"""Canonical OpenShell configuration defaults, validation, and renderers.

Base defaults mirror PenguinTech's latest OpenShell configuration in
``experiments/openshell/`` and ``admin/config/openshell/gateway.toml``
(Schema v2) and OpenShell Policy Schema v1 (``agent-policy.yaml``), hardened
for multi-tenant cluster deployments (``allow_unauthenticated_users`` defaults
to ``False`` rather than ``True``; operators can toggle it explicitly for
local dev).

Every field and toggle is editable via Management API, WebUI, MCP, and CLI.
"""

from __future__ import annotations

import copy
import ipaddress
import re
from typing import Any
from urllib.parse import urlparse

import yaml

VALID_COMPUTE_DRIVERS = ("vm", "kata-clh", "docker", "podman")
VALID_POLICY_DRIVERS = ("openshell-driver-vm", "kata-clh", "docker", "podman")
VALID_DEFAULT_EGRESS = ("deny", "allow")
VALID_CREDENTIAL_MODES = ("proxy-inject", "disabled")
VALID_CREDENTIAL_SOURCES = ("system-keychain", "waddleai-proxy", "vault")
VALID_DISPLAY_BACKENDS = ("wayland", "x11", "headless")
VALID_GATEWAY_SCHEMES = ("http", "https", "grpc", "grpcs")
VALID_LANDLOCK_MODES = ("best_effort", "hard_requirement", "disabled")
VALID_SANDBOX_AGENTS = ("claude", "codex", "agy", "opencode")

_MIN_VCPUS = 1
_MAX_VCPUS = 128
_MIN_MEMORY_MIB = 512
_MAX_MEMORY_MIB = 524_288
_MIN_OVERLAY_DISK_GIB = 1
_MAX_OVERLAY_DISK_GIB = 2048
_MIN_UID_GID = 0
_MAX_UID_GID = 65_535
_MIN_SANDBOXES = 1
_MAX_SANDBOXES = 1024
_MIN_IDLE_TIMEOUT = 60
_MAX_IDLE_TIMEOUT = 86_400
_MIN_SAFE_FETCH_BYTES = 1024
_MAX_SAFE_FETCH_BYTES = 20_971_520
_MIN_SAFE_FETCH_TIMEOUT = 1
_MAX_SAFE_FETCH_TIMEOUT = 120
_MIN_BIND_MOUNTS = 1
_MAX_BIND_MOUNTS = 3
_MAX_LIST_ITEMS = 128
_MAX_POLICY_YAML_BYTES = 65_536

_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9*.-]{1,253}$")
_BINARY_RE = re.compile(r"^/[a-zA-Z0-9._/@+-]{1,255}$")
_HOST_PATH_RE = re.compile(r"^(~?/[a-zA-Z0-9._/@+-]{1,255})$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")
_LOCAL_TARGET_RE = re.compile(r"^[a-zA-Z0-9.-]{1,253}:[0-9]{1,5}$")
_SINGLE_LABEL_HOST_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
_CLUSTER_HOST_SUFFIXES = (".svc", ".svc.cluster.local", ".cluster.local", ".local", ".internal")

_PENGUINTECH_CLOUD_DOMAINS = ("*.penguintech.cloud",)
_MODEL_PROVIDER_DOMAINS = (
    "*.anthropic.com",
    "api.anthropic.com",
    "claude.ai",
    "claude.com",
    "console.anthropic.com",
    "platform.claude.com",
    "api.openai.com",
    "auth.openai.com",
    "chatgpt.com",
    "platform.openai.com",
    "generativelanguage.googleapis.com",
    "oauth2.googleapis.com",
    "accounts.google.com",
    "antigravity.google",
    "*.googleapis.com",
)
_GITHUB_DOMAINS = (
    "github.com",
    "api.github.com",
    "api.githubcopilot.com",
    "*.githubusercontent.com",
    "ghcr.io",
)
_PACKAGE_REGISTRY_DOMAINS = (
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "crates.io",
    "static.crates.io",
    "index.crates.io",
    "proxy.golang.org",
)

_DEFAULT_ALLOW_DOMAINS = [
    *_PENGUINTECH_CLOUD_DOMAINS,
    *_MODEL_PROVIDER_DOMAINS,
    *_GITHUB_DOMAINS,
    *_PACKAGE_REGISTRY_DOMAINS,
]

_DEFAULT_ALLOWED_BINARIES = [
    "/usr/local/bin/agy",
    "/usr/local/bin/claude",
    "/usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
    "/usr/local/bin/codex",
    "/usr/local/bin/opencode",
    "/usr/bin/node",
    "/usr/bin/npm",
    "/usr/bin/cargo",
    "/usr/bin/git",
    "/usr/bin/gh",
    "/usr/bin/curl",
    "/usr/bin/python3",
]

_NETWORK_POLICY_GROUPS = (
    ("penguintech_cloud", "penguintech-cloud", frozenset(_PENGUINTECH_CLOUD_DOMAINS)),
    ("model_providers", "model-providers", frozenset(_MODEL_PROVIDER_DOMAINS)),
    ("github", "github", frozenset(_GITHUB_DOMAINS)),
    ("package_registries", "package-registries", frozenset(_PACKAGE_REGISTRY_DOMAINS)),
)


def default_openshell_config(
    *, bundled_gateway_url: str = "http://waddleai-openshell:17670"
) -> dict[str, Any]:
    """Return a deep copy of the PenguinTech base OpenShell configuration."""
    return copy.deepcopy(
        {
            "enabled": False,
            "gateway_url": bundled_gateway_url,
            "policy_name": "penguintech-agent-default",
            "schema_version": 2,
            "policy_version": "1",
            # Gateway & auth
            "compute_driver": "vm",
            "allow_unauthenticated_users": False,
            "max_sandboxes_per_tenant": 16,
            "sandbox_idle_timeout_seconds": 1800,
            "policy_prover_enabled": True,
            "enforce_waddleai_proxy": True,
            "client_bootstrap_enabled": True,
            # Compute / VM driver
            "compute": {
                "driver": "openshell-driver-vm",
                "rootfs_immutable": True,
                "rootfs_ephemeral_overlay": True,
                "vcpus": 4,
                "memory_mib": 8192,
                "overlay_disk_gib": 20,
                "enable_bind_mounts": True,
                "allow_driver_config": True,
                "sandbox_uid": 1000,
                "sandbox_gid": 1000,
                "resource_admission_enabled": False,
            },
            # Network egress & local proxy rules
            "network": {
                "default_egress": "deny",
                "audit_blocked": True,
                "deny_cidrs": [
                    "169.254.169.254/32",
                    "10.0.0.0/8",
                    "172.16.0.0/12",
                    "192.168.0.0/16",
                ],
                "allow_domains": list(_DEFAULT_ALLOW_DOMAINS),
                "allow_local_proxies": [
                    {"name": "ollama", "target": "127.0.0.1:11434"},
                ],
            },
            # Proxy-mediated credential injection (header/routing bindings only — never raw secrets)
            "credentials": {
                "mode": "proxy-inject",
                "allow_sandbox_env_secrets": False,
                "source": "system-keychain",
                "keychain_service": "penguintech-openshell",
                "keys": [
                    {
                        "name": "ANTHROPIC_API_KEY",
                        "target_domain": "api.anthropic.com",
                        "header": "x-api-key",
                        "prefix": "",
                    },
                    {
                        "name": "OPENAI_API_KEY",
                        "target_domain": "api.openai.com",
                        "header": "Authorization",
                        "prefix": "Bearer ",
                    },
                    {
                        "name": "GEMINI_API_KEY",
                        "target_domain": "generativelanguage.googleapis.com",
                        "header": "x-goog-api-key",
                        "prefix": "",
                    },
                    {
                        "name": "GITHUB_TOKEN",
                        "target_domain": "api.github.com",
                        "header": "Authorization",
                        "prefix": "Bearer ",
                    },
                ],
            },
            # Filesystem boundaries (Policy Schema v1 filesystem_policy + host deny list)
            "filesystem": {
                "workspace_rw": True,
                "include_workdir": True,
                "read_only": ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"],
                "read_write": [
                    "/tmp",  # noqa: S108 -- OpenShell sandbox mount policy path
                    "/dev/null",
                    "/dev/ptmx",
                    "/dev/pts",
                    "/workspace/project",
                    "/workspace/.git-common",
                    "/sandbox",
                    "/home/ubuntu",
                    "/home/sandbox",
                ],
                "deny_host_paths": [
                    "~/.ssh",
                    "~/.aws",
                    "~/.kube",
                    "~/.gnupg",
                ],
            },
            # Landlock sandbox enforcement mode
            "landlock": {
                "compatibility": "best_effort",
            },
            # Display / GUI forwarding (Ubuntu 26.04 LTS defaults: Wayland + XWayland;
            # other OSes/distros may need different socket/display values)
            "display": {
                "enabled": False,
                "backend": "wayland",
                "wayland_display": "wayland-0",
                "x11_display": ":0",
                "xdg_runtime_dir": "/run/user/1000",
                "disable_dbus_keyring_when_headless": True,
            },
            # Brokered safe web fetch / SearXNG controls (stored outside agent-policy.yaml)
            "safe_fetch": {
                "enabled": True,
                "searxng_url": "http://127.0.0.1:18888",
                "max_bytes": 2_097_152,
                "timeout_seconds": 15,
                "dnsbl_enabled": True,
                "cloudflare_malware_dns": True,
                "urlhaus_enabled": True,
                "sanitize_prompt_injections": True,
                "deny_domains": [],
            },
            # Sandbox runtime metadata (stored outside agent-policy.yaml)
            "sandbox_runtime": {
                "openshell_version": "0.1.12",
                "default_rootfs_path": "~/.local/share/openshell/agent-rootfs.tar.gz",
                "ephemeral_no_keep": True,
                "max_bind_mounts": 3,
                "vm_local_keyring": True,
                "agy_disable_terminal_sandbox": True,
                "agy_color_scheme": "solarized dark",
                "enabled_agents": list(VALID_SANDBOX_AGENTS),
            },
            # Execution allowlist (OPA require_binary_identity: true) & optional raw override YAML
            "allowed_binaries": list(_DEFAULT_ALLOWED_BINARIES),
            "custom_policy_yaml": "",
        }
    )


def merge_openshell_config(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a partial update dict onto a base OpenShell config without mutating either."""
    merged = copy.deepcopy(base)
    nested_sections = (
        "compute",
        "network",
        "credentials",
        "filesystem",
        "landlock",
        "display",
        "safe_fetch",
        "sandbox_runtime",
    )
    for key, value in patch.items():
        if value is None:
            continue
        if key in nested_sections and isinstance(value, dict) and isinstance(merged.get(key), dict):
            for sub_key, sub_val in value.items():
                if sub_val is not None:
                    merged[key][sub_key] = copy.deepcopy(sub_val)
        elif key in merged:
            merged[key] = copy.deepcopy(value)
    return merged


def _check_int_range(name: str, val: Any, low: int, high: int) -> str | None:
    if isinstance(val, bool) or not isinstance(val, int) or not (low <= val <= high):
        return f"{name} must be an integer between {low} and {high}"
    return None


def _validate_searxng_url(raw_url: str) -> str | None:
    """Ensure ``safe_fetch.searxng_url`` targets loopback or a cluster-internal hostname."""
    if not raw_url:
        return None
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return "safe_fetch.searxng_url must be a valid http or https URL"
    if parsed.username is not None or parsed.password is not None:
        return "safe_fetch.searxng_url must not contain embedded credentials"
    try:
        _ = parsed.port
    except ValueError:
        return "safe_fetch.searxng_url has an invalid port"

    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost":
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _SINGLE_LABEL_HOST_RE.match(host) or host.endswith(_CLUSTER_HOST_SUFFIXES):
            return None
        return (
            "safe_fetch.searxng_url must target loopback (127.0.0.1, localhost, ::1) "
            f"or a cluster-internal hostname (got {host!r})"
        )
    if not ip.is_loopback:
        return f"safe_fetch.searxng_url must not target non-loopback IP literals (got {host!r})"
    return None


def validate_openshell_config(cfg: dict[str, Any]) -> str | None:
    """Validate a complete OpenShell configuration dict; return error string or None."""
    gateway_url = cfg.get("gateway_url", "")
    if gateway_url:
        parsed = urlparse(str(gateway_url))
        if parsed.scheme not in VALID_GATEWAY_SCHEMES or not parsed.netloc:
            return (
                f"gateway_url must be a valid URL with scheme in {', '.join(VALID_GATEWAY_SCHEMES)}"
            )

    if cfg.get("compute_driver") not in VALID_COMPUTE_DRIVERS:
        return f"compute_driver must be one of: {', '.join(VALID_COMPUTE_DRIVERS)}"

    err = _check_int_range(
        "max_sandboxes_per_tenant",
        cfg.get("max_sandboxes_per_tenant"),
        _MIN_SANDBOXES,
        _MAX_SANDBOXES,
    ) or _check_int_range(
        "sandbox_idle_timeout_seconds",
        cfg.get("sandbox_idle_timeout_seconds"),
        _MIN_IDLE_TIMEOUT,
        _MAX_IDLE_TIMEOUT,
    )
    if err:
        return err

    compute = cfg.get("compute") or {}
    if compute.get("driver") not in VALID_POLICY_DRIVERS:
        return f"compute.driver must be one of: {', '.join(VALID_POLICY_DRIVERS)}"
    err = (
        _check_int_range("compute.vcpus", compute.get("vcpus"), _MIN_VCPUS, _MAX_VCPUS)
        or _check_int_range(
            "compute.memory_mib", compute.get("memory_mib"), _MIN_MEMORY_MIB, _MAX_MEMORY_MIB
        )
        or _check_int_range(
            "compute.overlay_disk_gib",
            compute.get("overlay_disk_gib"),
            _MIN_OVERLAY_DISK_GIB,
            _MAX_OVERLAY_DISK_GIB,
        )
        or _check_int_range(
            "compute.sandbox_uid", compute.get("sandbox_uid"), _MIN_UID_GID, _MAX_UID_GID
        )
        or _check_int_range(
            "compute.sandbox_gid", compute.get("sandbox_gid"), _MIN_UID_GID, _MAX_UID_GID
        )
    )
    if err:
        return err

    network = cfg.get("network") or {}
    if network.get("default_egress") not in VALID_DEFAULT_EGRESS:
        return f"network.default_egress must be one of: {', '.join(VALID_DEFAULT_EGRESS)}"

    deny_cidrs = network.get("deny_cidrs") or []
    if len(deny_cidrs) > _MAX_LIST_ITEMS:
        return f"network.deny_cidrs cannot exceed {_MAX_LIST_ITEMS} entries"
    for cidr in deny_cidrs:
        try:
            ipaddress.ip_network(str(cidr), strict=False)
        except ValueError:
            return f"invalid CIDR in network.deny_cidrs: {cidr!r}"

    allow_domains = network.get("allow_domains") or []
    if len(allow_domains) > _MAX_LIST_ITEMS:
        return f"network.allow_domains cannot exceed {_MAX_LIST_ITEMS} entries"
    for dom in allow_domains:
        if not isinstance(dom, str) or not _DOMAIN_RE.match(dom):
            return f"invalid domain in network.allow_domains: {dom!r}"

    local_proxies = network.get("allow_local_proxies") or []
    if len(local_proxies) > _MAX_LIST_ITEMS:
        return f"network.allow_local_proxies cannot exceed {_MAX_LIST_ITEMS} entries"
    for proxy in local_proxies:
        if not isinstance(proxy, dict) or not proxy.get("name") or not proxy.get("target"):
            return "each network.allow_local_proxies entry must have 'name' and 'target'"
        if not _LOCAL_TARGET_RE.match(str(proxy["target"])):
            return f"invalid local proxy target (expected host:port): {proxy['target']!r}"

    creds = cfg.get("credentials") or {}
    if creds.get("mode") not in VALID_CREDENTIAL_MODES:
        return f"credentials.mode must be one of: {', '.join(VALID_CREDENTIAL_MODES)}"
    if creds.get("source") not in VALID_CREDENTIAL_SOURCES:
        return f"credentials.source must be one of: {', '.join(VALID_CREDENTIAL_SOURCES)}"
    keys = creds.get("keys") or []
    if len(keys) > _MAX_LIST_ITEMS:
        return f"credentials.keys cannot exceed {_MAX_LIST_ITEMS} entries"
    for binding in keys:
        if not isinstance(binding, dict):
            return "each credentials.keys entry must be an object"
        if "value" in binding or "secret" in binding or "api_key" in binding:
            return "credentials.keys must only declare header bindings, never raw secret values"
        if not _ENV_NAME_RE.match(str(binding.get("name", ""))):
            return f"invalid credential key name: {binding.get('name')!r}"
        if not _DOMAIN_RE.match(str(binding.get("target_domain", ""))):
            return f"invalid credential target_domain: {binding.get('target_domain')!r}"
        if not _HEADER_RE.match(str(binding.get("header", ""))):
            return f"invalid credential header: {binding.get('header')!r}"

    fs = cfg.get("filesystem") or {}
    for field_name in ("read_only", "read_write"):
        paths = fs.get(field_name) or []
        if not isinstance(paths, list):
            return f"filesystem.{field_name} must be a list of absolute paths"
        if len(paths) > _MAX_LIST_ITEMS:
            return f"filesystem.{field_name} cannot exceed {_MAX_LIST_ITEMS} entries"
        for p in paths:
            if not isinstance(p, str) or not _BINARY_RE.match(p):
                return f"filesystem.{field_name} entries must be absolute paths (got {p!r})"

    deny_paths = fs.get("deny_host_paths") or []
    if len(deny_paths) > _MAX_LIST_ITEMS:
        return f"filesystem.deny_host_paths cannot exceed {_MAX_LIST_ITEMS} entries"
    for p in deny_paths:
        if not isinstance(p, str) or not _HOST_PATH_RE.match(p):
            return f"filesystem.deny_host_paths entries must be absolute or ~/ paths (got {p!r})"

    landlock = cfg.get("landlock") or {}
    if landlock.get("compatibility") not in VALID_LANDLOCK_MODES:
        return f"landlock.compatibility must be one of: {', '.join(VALID_LANDLOCK_MODES)}"

    display = cfg.get("display") or {}
    if display.get("backend") not in VALID_DISPLAY_BACKENDS:
        return f"display.backend must be one of: {', '.join(VALID_DISPLAY_BACKENDS)}"
    xdg_dir = str(display.get("xdg_runtime_dir", ""))
    if xdg_dir and not _BINARY_RE.match(xdg_dir):
        return f"display.xdg_runtime_dir must be an absolute path (got {xdg_dir!r})"

    safe_fetch = cfg.get("safe_fetch") or {}
    searxng_err = _validate_searxng_url(str(safe_fetch.get("searxng_url", "")).strip())
    if searxng_err:
        return searxng_err
    err = _check_int_range(
        "safe_fetch.max_bytes",
        safe_fetch.get("max_bytes"),
        _MIN_SAFE_FETCH_BYTES,
        _MAX_SAFE_FETCH_BYTES,
    ) or _check_int_range(
        "safe_fetch.timeout_seconds",
        safe_fetch.get("timeout_seconds"),
        _MIN_SAFE_FETCH_TIMEOUT,
        _MAX_SAFE_FETCH_TIMEOUT,
    )
    if err:
        return err
    deny_domains = safe_fetch.get("deny_domains") or []
    if not isinstance(deny_domains, list) or len(deny_domains) > _MAX_LIST_ITEMS:
        return f"safe_fetch.deny_domains must be a list of at most {_MAX_LIST_ITEMS} entries"
    for dom in deny_domains:
        if not isinstance(dom, str) or not _DOMAIN_RE.match(dom):
            return f"invalid domain in safe_fetch.deny_domains: {dom!r}"

    runtime = cfg.get("sandbox_runtime") or {}
    err = _check_int_range(
        "sandbox_runtime.max_bind_mounts",
        runtime.get("max_bind_mounts"),
        _MIN_BIND_MOUNTS,
        _MAX_BIND_MOUNTS,
    )
    if err:
        return err
    rootfs_path = str(runtime.get("default_rootfs_path", ""))
    if rootfs_path and not _HOST_PATH_RE.match(rootfs_path):
        return (
            "sandbox_runtime.default_rootfs_path must be an absolute or ~/ path "
            f"(got {rootfs_path!r})"
        )
    enabled_agents = runtime.get("enabled_agents")
    if not isinstance(enabled_agents, list):
        return "sandbox_runtime.enabled_agents must be a list"
    for agent in enabled_agents:
        if agent not in VALID_SANDBOX_AGENTS:
            return (
                "sandbox_runtime.enabled_agents entries must be one of: "
                f"{', '.join(VALID_SANDBOX_AGENTS)} (got {agent!r})"
            )

    allowed_bins = cfg.get("allowed_binaries") or []
    if len(allowed_bins) > _MAX_LIST_ITEMS:
        return f"allowed_binaries cannot exceed {_MAX_LIST_ITEMS} entries"
    for b in allowed_bins:
        if not isinstance(b, str) or not _BINARY_RE.match(b):
            return f"allowed_binaries entries must be absolute paths (got {b!r})"

    custom_yaml = cfg.get("custom_policy_yaml") or ""
    if len(str(custom_yaml).encode("utf-8")) > _MAX_POLICY_YAML_BYTES:
        return f"custom_policy_yaml exceeds maximum size of {_MAX_POLICY_YAML_BYTES} bytes"

    return None


def _toml_bool(val: Any) -> str:
    return "true" if val else "false"


def render_gateway_toml(cfg: dict[str, Any]) -> str:
    """Render an OpenShell Schema v2 ``gateway.toml`` from structured config."""
    compute = cfg.get("compute") or {}
    vcpus = int(compute.get("vcpus", 4))
    mem_mib = int(compute.get("memory_mib", 8192))
    overlay_disk_mib = int(compute.get("overlay_disk_gib", 20)) * 1024
    enable_bind_mounts = _toml_bool(compute.get("enable_bind_mounts", True))
    allow_driver_config = _toml_bool(compute.get("allow_driver_config", True))
    sandbox_uid = int(compute.get("sandbox_uid", 1000))
    sandbox_gid = int(compute.get("sandbox_gid", 1000))
    resource_admission = _toml_bool(compute.get("resource_admission_enabled", False))
    allow_unauth = _toml_bool(cfg.get("allow_unauthenticated_users", False))
    driver = str(cfg.get("compute_driver", "vm"))

    return (
        "# Generated by WaddleAI OpenShell Configuration (Schema v2)\n"
        "[openshell]\n"
        f"version = {int(cfg.get('schema_version', 2))}\n\n"
        "[openshell.gateway]\n"
        f'compute_driver = "{driver}"\n\n'
        "[openshell.gateway.auth]\n"
        f"allow_unauthenticated_users = {allow_unauth}\n\n"
        "[openshell.drivers.vm]\n"
        f"vcpus = {vcpus}\n"
        f"mem_mib = {mem_mib}\n"
        f"overlay_disk_mib = {overlay_disk_mib}\n"
        f"enable_bind_mounts = {enable_bind_mounts}\n"
        f"allow_driver_config = {allow_driver_config}\n"
        f"sandbox_uid = {sandbox_uid}\n"
        f"sandbox_gid = {sandbox_gid}\n\n"
        "[openshell.drivers.vm.resource_admission]\n"
        f"enabled = {resource_admission}\n"
    )


def _partition_network_policies(
    allow_domains: list[str], allowed_binaries: list[str]
) -> dict[str, dict[str, Any]]:
    """Partition allowed egress domains into OpenShell Policy Schema v1 groups."""
    known_domains: set[str] = set()
    grouped: dict[str, list[str]] = {}
    for key, _name, domain_set in _NETWORK_POLICY_GROUPS:
        known_domains.update(domain_set)
        grouped[key] = [d for d in allow_domains if d in domain_set]
    custom_domains = [d for d in allow_domains if d not in known_domains]

    binaries = [{"path": b} for b in allowed_binaries]
    policies: dict[str, dict[str, Any]] = {}
    for key, name, _domain_set in _NETWORK_POLICY_GROUPS:
        if grouped[key]:
            policies[key] = {
                "name": name,
                "endpoints": [{"host": d, "port": 443} for d in grouped[key]],
                "binaries": list(binaries),
            }
    if custom_domains:
        policies["custom_allow"] = {
            "name": "custom-allow",
            "endpoints": [{"host": d, "port": 443} for d in custom_domains],
            "binaries": list(binaries),
        }
    return policies


def render_agent_policy_yaml(cfg: dict[str, Any]) -> str:
    """Render a genuine OpenShell Policy Schema v1 ``agent-policy.yaml``.

    Top-level ``name`` and non-policy sections (``display``, ``credentials``,
    ``safe_fetch``, ``sandbox_runtime``) are intentionally omitted so
    ``openshell policy lint`` accepts the rendered document.
    """
    custom = (cfg.get("custom_policy_yaml") or "").strip()
    if custom:
        return custom + "\n"

    fs = cfg.get("filesystem") or {}
    landlock = cfg.get("landlock") or {}
    network = cfg.get("network") or {}
    allow_domains = list(network.get("allow_domains") or [])
    allowed_binaries = list(cfg.get("allowed_binaries") or [])

    doc: dict[str, Any] = {
        "version": 1,
        "filesystem_policy": {
            "include_workdir": bool(fs.get("include_workdir", True)),
            "read_only": list(fs.get("read_only") or []),
            "read_write": list(fs.get("read_write") or []),
        },
        "landlock": {
            "compatibility": str(landlock.get("compatibility", "best_effort")),
        },
        "network_policies": _partition_network_policies(allow_domains, allowed_binaries),
    }

    return yaml.safe_dump(doc, sort_keys=False)


def lint_agent_policy_yaml(yaml_text: str) -> list[str]:
    """Lint an OpenShell Policy Schema v1 YAML document and return error strings."""
    if not isinstance(yaml_text, str):
        return ["policy YAML must be a string"]
    if len(yaml_text.encode("utf-8")) > _MAX_POLICY_YAML_BYTES:
        return [f"policy YAML exceeds maximum size of {_MAX_POLICY_YAML_BYTES} bytes"]
    try:
        doc = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return [f"invalid YAML syntax: {exc}"]
    if not isinstance(doc, dict):
        return ["policy YAML must be a mapping/object"]

    errors: list[str] = []
    if "name" in doc:
        errors.append(
            "unknown field 'name' in authored policy (not allowed in OpenShell Policy Schema v1)"
        )

    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        errors.append("policy 'version' must be integer 1")

    fs_policy = doc.get("filesystem_policy")
    read_write = fs_policy.get("read_write") if isinstance(fs_policy, dict) else None
    if not isinstance(read_write, list):
        errors.append(
            "filesystem_policy.read_write must be a list including '/dev/ptmx' and '/dev/pts'"
        )
    else:
        for required_path in ("/dev/ptmx", "/dev/pts"):
            if required_path not in read_write:
                errors.append(f"filesystem_policy.read_write must include {required_path!r}")

    landlock = doc.get("landlock")
    if landlock is not None and (
        not isinstance(landlock, dict) or landlock.get("compatibility") not in VALID_LANDLOCK_MODES
    ):
        errors.append(f"landlock.compatibility must be one of: {', '.join(VALID_LANDLOCK_MODES)}")

    net_policies = doc.get("network_policies")
    if isinstance(net_policies, dict):
        for group_key, group_val in net_policies.items():
            if not isinstance(group_val, dict):
                errors.append(f"network_policies.{group_key} must be an object")
                continue
            endpoints = group_val.get("endpoints")
            if not isinstance(endpoints, list) or len(endpoints) == 0:
                errors.append(f"network_policies.{group_key}.endpoints must be a non-empty list")
            binaries = group_val.get("binaries")
            if not isinstance(binaries, list) or len(binaries) == 0:
                errors.append(
                    f"network_policies.{group_key}.binaries must be a non-empty list "
                    "(require_binary_identity)"
                )

    return errors
