"""Unit tests for OpenShell configuration and client bootstrap routes: /api/v1/openshell/*."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import yaml

MODULE = "services.management.app.api.v1.openshell"


@pytest.fixture(autouse=True)
def openshell_db(tmp_path, monkeypatch):
    """Real sqlite penguin-dal DB with shared tables patched onto management extensions."""
    from penguin_dal import DAL

    from shared.database.models import define_tables

    database = DAL(f"sqlite:///{tmp_path / 'openshell.db'}")
    define_tables(database)
    monkeypatch.setattr("services.management.app.extensions.db", database)
    yield database
    database.close()


class TestOpenShellFlags:
    """Tests for GET /api/v1/openshell/flags."""

    async def test_flags_default_off(self, client, auth_headers: dict) -> None:
        """Feature flag defaults to OFF."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=False):
            resp = await client.get("/api/v1/openshell/flags", headers=auth_headers)
        assert resp.status_code == 200
        assert await resp.get_json() == {"openshell": False}

    async def test_flags_enabled(self, client, auth_headers: dict) -> None:
        """Feature flag returns True when enabled for the org."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.get("/api/v1/openshell/flags", headers=auth_headers)
        assert resp.status_code == 200
        assert await resp.get_json() == {"openshell": True}

    async def test_flags_requires_auth(self, client) -> None:
        """Unauthenticated calls return 401."""
        resp = await client.get("/api/v1/openshell/flags")
        assert resp.status_code == 401


class TestOpenShellConfig:
    """Tests for GET/PUT /api/v1/openshell/config and POST .../reset."""

    async def test_config_flag_off_returns_404(self, client, auth_headers: dict) -> None:
        """Config endpoints fail closed with 404 when waddleai.openshell is OFF."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=False):
            resp = await client.get("/api/v1/openshell/config", headers=auth_headers)
        assert resp.status_code == 404

    async def test_config_non_admin_forbidden(self, client, user_auth_headers: dict) -> None:
        """Non-admin callers cannot read or mutate OpenShell server config."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.get("/api/v1/openshell/config", headers=user_auth_headers)
        assert resp.status_code == 403

    async def test_get_base_penguintech_defaults_when_unconfigured(
        self, client, auth_headers: dict
    ) -> None:
        """Unconfigured org receives PenguinTech experiments defaults + Schema v2/v1 renders."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.get("/api/v1/openshell/config", headers=auth_headers)
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["configured"] is False
        assert data["enabled"] is False
        assert data["policy_name"] == "penguintech-agent-default"
        assert data["compute_driver"] == "vm"
        assert data["allow_unauthenticated_users"] is False
        assert data["compute"]["vcpus"] == 4
        assert data["compute"]["memory_mib"] == 8192
        assert data["compute"]["overlay_disk_gib"] == 20
        assert data["compute"]["enable_bind_mounts"] is True
        assert data["compute"]["allow_driver_config"] is True
        assert data["compute"]["sandbox_uid"] == 1000
        assert data["compute"]["sandbox_gid"] == 1000
        assert data["compute"]["resource_admission_enabled"] is False
        assert data["network"]["default_egress"] == "deny"
        assert "169.254.169.254/32" in data["network"]["deny_cidrs"]
        assert "*.penguintech.cloud" in data["network"]["allow_domains"]
        assert "*.anthropic.com" in data["network"]["allow_domains"]
        assert "claude.ai" in data["network"]["allow_domains"]
        assert "claude.com" in data["network"]["allow_domains"]
        assert "chatgpt.com" in data["network"]["allow_domains"]
        assert "accounts.google.com" in data["network"]["allow_domains"]
        assert "antigravity.google" in data["network"]["allow_domains"]
        assert "api.githubcopilot.com" in data["network"]["allow_domains"]
        assert "index.crates.io" in data["network"]["allow_domains"]
        assert (
            "/usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            in data["allowed_binaries"]
        )
        assert "/usr/local/bin/opencode" in data["allowed_binaries"]
        assert data["display"]["enabled"] is False
        assert data["display"]["backend"] == "wayland"
        assert data["display"]["wayland_display"] == "wayland-0"
        assert data["display"]["x11_display"] == ":0"
        assert data["display"]["xdg_runtime_dir"] == "/run/user/1000"
        assert data["display"]["disable_dbus_keyring_when_headless"] is True
        assert data["credentials"]["mode"] == "proxy-inject"
        assert data["credentials"]["allow_sandbox_env_secrets"] is False
        assert data["filesystem"]["workspace_rw"] is True
        assert data["filesystem"]["include_workdir"] is True
        assert "/dev/ptmx" in data["filesystem"]["read_write"]
        assert "/dev/pts" in data["filesystem"]["read_write"]
        assert "/workspace/.git-common" in data["filesystem"]["read_write"]
        assert "~/.ssh" in data["filesystem"]["deny_host_paths"]
        assert data["landlock"]["compatibility"] == "best_effort"
        assert data["safe_fetch"]["enabled"] is True
        assert data["safe_fetch"]["searxng_url"] == "http://127.0.0.1:18888"
        assert data["safe_fetch"]["max_bytes"] == 2_097_152
        assert data["safe_fetch"]["timeout_seconds"] == 15
        assert data["sandbox_runtime"]["openshell_version"] == "0.1.12"
        assert data["sandbox_runtime"]["max_bind_mounts"] == 3
        assert data["sandbox_runtime"]["enabled_agents"] == ["claude", "codex", "agy", "opencode"]
        assert "version = 2" in data["gateway_toml"]
        assert "overlay_disk_mib = 20480" in data["gateway_toml"]
        assert "enable_bind_mounts = true" in data["gateway_toml"]
        assert "allow_driver_config = true" in data["gateway_toml"]
        assert "sandbox_uid = 1000" in data["gateway_toml"]
        assert "sandbox_gid = 1000" in data["gateway_toml"]
        assert "[openshell.drivers.vm.resource_admission]" in data["gateway_toml"]
        assert "enabled = false" in data["gateway_toml"]

        policy_doc = yaml.safe_load(data["agent_policy_yaml"])
        assert type(policy_doc["version"]) is int
        assert policy_doc["version"] == 1
        assert "name" not in policy_doc
        assert "display" not in policy_doc
        assert "safe_fetch" not in policy_doc
        assert "sandbox_runtime" not in policy_doc
        assert "/dev/ptmx" in policy_doc["filesystem_policy"]["read_write"]
        assert "/dev/pts" in policy_doc["filesystem_policy"]["read_write"]
        assert "/workspace/.git-common" in policy_doc["filesystem_policy"]["read_write"]
        assert policy_doc["landlock"] == {"compatibility": "best_effort"}
        assert set(policy_doc["network_policies"].keys()) == {
            "penguintech_cloud",
            "model_providers",
            "github",
            "package_registries",
        }
        for group in policy_doc["network_policies"].values():
            assert group["endpoints"]
            assert group["binaries"]

    async def test_put_partial_update_and_reset_to_defaults(
        self, client, auth_headers: dict
    ) -> None:
        """PUT deep-merges nested toggles/fields and POST /reset restores base defaults."""
        patch_payload = {
            "enabled": True,
            "gateway_url": "https://openshell.internal:17670",
            "compute_driver": "kata-clh",
            "compute": {"vcpus": 8, "memory_mib": 16384, "resource_admission_enabled": True},
            "network": {
                "audit_blocked": False,
                "allow_domains": ["api.github.com", "pypi.org", "custom.example.org"],
            },
            "filesystem": {"workspace_rw": False},
            "landlock": {"compatibility": "hard_requirement"},
            "safe_fetch": {"searxng_url": "http://searxng.waddleai.svc.cluster.local:8080"},
            "allowed_binaries": ["/usr/bin/git", "/usr/bin/python3"],
        }
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            put1 = await client.put(
                "/api/v1/openshell/config", json=patch_payload, headers=auth_headers
            )
            assert put1.status_code == 200
            body1 = await put1.get_json()
            assert body1["configured"] is True
            assert body1["enabled"] is True
            assert body1["compute_driver"] == "kata-clh"
            assert body1["compute"]["vcpus"] == 8
            assert body1["compute"]["memory_mib"] == 16384
            assert body1["compute"]["resource_admission_enabled"] is True
            assert body1["compute"]["rootfs_immutable"] is True
            assert body1["network"]["default_egress"] == "deny"
            assert body1["network"]["audit_blocked"] is False
            assert body1["filesystem"]["workspace_rw"] is False
            assert body1["landlock"]["compatibility"] == "hard_requirement"
            assert (
                body1["safe_fetch"]["searxng_url"]
                == "http://searxng.waddleai.svc.cluster.local:8080"
            )
            assert "vcpus = 8" in body1["gateway_toml"]
            assert (
                "[openshell.drivers.vm.resource_admission]\nenabled = true" in body1["gateway_toml"]
            )
            policy_doc = yaml.safe_load(body1["agent_policy_yaml"])
            assert "custom_allow" in policy_doc["network_policies"]
            assert policy_doc["network_policies"]["custom_allow"]["name"] == "custom-allow"

            # Partial update preserves previously saved values
            put2 = await client.put(
                "/api/v1/openshell/config",
                json={"max_sandboxes_per_tenant": 64},
                headers=auth_headers,
            )
            assert put2.status_code == 200
            body2 = await put2.get_json()
            assert body2["public_id"] == body1["public_id"]
            assert body2["max_sandboxes_per_tenant"] == 64
            assert body2["compute"]["vcpus"] == 8

            # Reset restores PenguinTech base defaults
            reset_resp = await client.post("/api/v1/openshell/config/reset", headers=auth_headers)
            assert reset_resp.status_code == 200
            reset_body = await reset_resp.get_json()
            assert reset_body["enabled"] is False
            assert reset_body["compute_driver"] == "vm"
            assert reset_body["compute"]["vcpus"] == 4
            assert reset_body["compute"]["resource_admission_enabled"] is False
            assert reset_body["filesystem"]["workspace_rw"] is True
            assert reset_body["landlock"]["compatibility"] == "best_effort"

    async def test_put_rejects_invalid_inputs_and_raw_secrets(
        self, client, auth_headers: dict
    ) -> None:
        """Invalid schemes, bounds, URLs, custom YAML, or raw secret values return 400."""
        bad_payloads = [
            {"gateway_url": "ftp://bad.example"},
            {"compute_driver": "runc-unsafe"},
            {"max_sandboxes_per_tenant": 0},
            {"compute": {"vcpus": 0}},
            {"compute": {"sandbox_uid": -1}},
            {"compute": {"sandbox_gid": 70000}},
            {"network": {"deny_cidrs": ["not-a-cidr"]}},
            {"network": {"allow_local_proxies": [{"name": "ollama", "target": "bad-target"}]}},
            {
                "credentials": {
                    "keys": [
                        {
                            "name": "OPENAI_API_KEY",
                            "target_domain": "api.openai.com",
                            "header": "Authorization",
                            "secret": "sk-never-allowed",
                        }
                    ]
                }
            },
            {"filesystem": {"deny_host_paths": ["relative/path"]}},
            {"filesystem": {"read_only": ["relative/ro"]}},
            {"landlock": {"compatibility": "strict-invalid"}},
            {"display": {"backend": "quartz-invalid"}},
            {"display": {"xdg_runtime_dir": "relative/runtime"}},
            {"safe_fetch": {"searxng_url": "file:///etc/passwd"}},
            {"safe_fetch": {"searxng_url": "ftp://127.0.0.1:18888"}},
            {"safe_fetch": {"searxng_url": "http://user:pass@127.0.0.1:18888"}},
            {"safe_fetch": {"searxng_url": "http://8.8.8.8:8080"}},
            {"safe_fetch": {"searxng_url": "http://169.254.169.254/latest/meta-data"}},
            {"safe_fetch": {"searxng_url": "https://example.com"}},
            {"safe_fetch": {"max_bytes": 100}},
            {"safe_fetch": {"timeout_seconds": 999}},
            {"safe_fetch": {"deny_domains": ["bad domain"]}},
            {"sandbox_runtime": {"max_bind_mounts": 4}},
            {"sandbox_runtime": {"enabled_agents": ["unknown-agent"]}},
            {"allowed_binaries": ["relative/bin"]},
            {
                "custom_policy_yaml": (
                    "version: 1\n"
                    "name: forbidden-top-level-name\n"
                    "filesystem_policy:\n"
                    "  read_write: [/dev/ptmx, /dev/pts]\n"
                )
            },
        ]
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            for bad in bad_payloads:
                resp = await client.put("/api/v1/openshell/config", json=bad, headers=auth_headers)
                assert resp.status_code == 400, f"Expected 400 for {bad}, got {resp.status_code}"


class TestOpenShellPolicyLintAndBundles:
    """Tests for POST /api/v1/openshell/policy/lint and GET /api/v1/openshell/bundles."""

    async def test_policy_lint_active_org_default_is_valid(
        self, client, auth_headers: dict
    ) -> None:
        """Linting with empty body validates the org's rendered Policy Schema v1 YAML."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.post("/api/v1/openshell/policy/lint", json={}, headers=auth_headers)
        assert resp.status_code == 200
        assert await resp.get_json() == {"valid": True, "errors": []}

    async def test_policy_lint_rejects_root_name_and_missing_binaries(
        self, client, auth_headers: dict
    ) -> None:
        """Explicit policy YAML fails lint on top-level name and empty binaries list."""
        bad_yaml = (
            "version: 1\n"
            "name: penguintech-agent-default\n"
            "filesystem_policy:\n"
            "  read_write: [/tmp]\n"
            "network_policies:\n"
            "  github:\n"
            "    endpoints:\n"
            "      - host: github.com\n"
            "        port: 443\n"
            "    binaries: []\n"
        )
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.post(
                "/api/v1/openshell/policy/lint",
                json={"policy_yaml": bad_yaml},
                headers=auth_headers,
            )
        assert resp.status_code == 200
        body = await resp.get_json()
        assert body["valid"] is False
        assert any("name" in e for e in body["errors"])
        assert any("/dev/ptmx" in e for e in body["errors"])
        assert any("/dev/pts" in e for e in body["errors"])
        assert any("binaries" in e for e in body["errors"])

    async def test_policy_lint_denies_plain_user(self, client, user_auth_headers: dict) -> None:
        """Role.USER lacks openshell:read and receives 403."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            resp = await client.post(
                "/api/v1/openshell/policy/lint", json={}, headers=user_auth_headers
            )
        assert resp.status_code == 403

    async def test_get_bundles_returns_foundation_v08_metadata_and_flags(
        self, client, auth_headers: dict
    ) -> None:
        """GET /bundles returns exact Foundation v0.8 bundle contract and resolved flags."""
        flag_map = {
            "waddleai.openshell": True,
            "waddleai.service.openshell": False,
            "waddleai.app.openshell": True,
        }
        with patch(
            f"{MODULE}.is_feature_enabled",
            side_effect=lambda key, _did: flag_map.get(key, False),
        ):
            resp = await client.get("/api/v1/openshell/bundles", headers=auth_headers)
        assert resp.status_code == 200
        assert await resp.get_json() == {
            "openshell_flag_enabled": True,
            "bundles": [
                {
                    "id": "openshell-service",
                    "kind": "service",
                    "target": "svc-openshell",
                    "wit_package": "penguin:openshell-service@1.0.0",
                    "feature_flag": "waddleai.service.openshell",
                    "enabled": False,
                },
                {
                    "id": "openshell-app",
                    "kind": "app",
                    "target": "svc-openshell",
                    "wit_package": "penguin:openshell-app@1.0.0",
                    "feature_flag": "waddleai.app.openshell",
                    "enabled": True,
                },
            ],
        }


class TestOpenShellClientProfile:
    """Tests for GET /api/v1/openshell/client-profile."""

    async def test_client_profile_accessible_to_regular_user(
        self, client, auth_headers: dict, user_auth_headers: dict
    ) -> None:
        """Authenticated users / penguind fetch bootstrap profile incl. display/runtime blocks."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            await client.put(
                "/api/v1/openshell/config",
                json={
                    "enabled": True,
                    "gateway_url": "grpcs://openshell.internal:17670",
                    "display": {"enabled": True, "backend": "wayland"},
                },
                headers=auth_headers,
            )
            resp = await client.get("/api/v1/openshell/client-profile", headers=user_auth_headers)
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["enabled"] is True
        assert data["gateway_url"] == "grpcs://openshell.internal:17670"
        assert data["spiffe_id"].startswith("spiffe://penguintech.io/")
        assert data["display"]["enabled"] is True
        assert data["display"]["backend"] == "wayland"
        assert data["landlock"]["compatibility"] == "best_effort"
        assert data["safe_fetch"]["searxng_url"] == "http://127.0.0.1:18888"
        assert data["sandbox_runtime"]["openshell_version"] == "0.1.12"
        assert "version = 2" in data["gateway_toml"]
        policy_doc = yaml.safe_load(data["agent_policy_yaml"])
        assert policy_doc["version"] == 1
        assert "name" not in policy_doc

    async def test_client_profile_blocked_when_bootstrap_disabled(
        self, client, auth_headers: dict, user_auth_headers: dict
    ) -> None:
        """Returns 403 when an admin disables client_bootstrap_enabled."""
        with patch(f"{MODULE}.is_feature_enabled", return_value=True):
            await client.put(
                "/api/v1/openshell/config",
                json={"client_bootstrap_enabled": False},
                headers=auth_headers,
            )
            resp = await client.get("/api/v1/openshell/client-profile", headers=user_auth_headers)
        assert resp.status_code == 403
