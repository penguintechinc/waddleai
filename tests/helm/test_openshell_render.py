"""Rendered-manifest assertions for the bundled OpenShell Helm templates.

Exercises real ``helm template`` output via ``tests.helm.conftest`` (``render``,
``find``, ``find_optional``) to verify Schema v2 ``gateway.toml``, OpenShell
Policy Schema v1 ``agent-policy.yaml``, Foundation v0.8 3-container topology,
UDS isolation, Tetragon ``wasm-host`` AF_UNIX confinement, PDB single-replica
suppression, and fail-closed security guards.
"""

from __future__ import annotations

import json
import subprocess
import tomllib

import pytest
import yaml

from tests.helm.conftest import CHART_DIR, find, find_optional, render

_SECRET_SUBSTRINGS = ("SECRET", "TOKEN", "PASSWORD", "KEY", "DATABASE", "PG_", "VALKEY", "REDIS")
_EXPECTED_UDS_VOLUMES = {
    "uds-c-native-broker",
    "uds-b-broker-native",
    "uds-a-class-s",
    "uds-a-class-a",
}


def _openshell_docs(docs: list[dict]) -> list[dict]:
    """Return every rendered resource belonging to the openshell component."""
    return [
        doc
        for doc in docs
        if (doc.get("metadata", {}).get("labels") or {}).get("app.kubernetes.io/component")
        == "openshell"
        or "openshell" in str(doc.get("metadata", {}).get("name", ""))
    ]


def _render_expect_failure(set_values: dict[str, str]) -> str:
    """Invoke ``helm template`` expecting a non-zero exit and return stderr."""
    cmd = ["helm", "template", "waddleai", ".", "-f", "values.yaml"]
    for key, value in set_values.items():
        cmd += ["--set", f"{key}={value}"]
    result = subprocess.run(cmd, cwd=CHART_DIR, capture_output=True, text=True)  # noqa: S603
    assert result.returncode != 0, "expected helm template to fail, but it succeeded"
    return result.stderr


class TestOpenShellDisabledByDefault:
    """Default chart values emit zero OpenShell objects."""

    def test_zero_openshell_resources_when_disabled(self) -> None:
        """No OpenShell manifests render under default values.yaml."""
        docs = render("values.yaml")
        assert _openshell_docs(docs) == []


class TestOpenShellConfigMapAndHardening:
    """Rendered ConfigMap, Deployment, and Service checks when enabled."""

    def test_configmap_renders_schema_v2_and_policy_v1(self) -> None:
        """ConfigMap emits valid gateway.toml v2, agent-policy.yaml v1, and bundles.json."""
        docs = render("values.yaml", set_values={"openshell.enabled": "true"})
        cm = find(docs, "ConfigMap", "waddleai-openshell-config")
        data = cm["data"]

        gateway = tomllib.loads(data["gateway.toml"])
        assert gateway["openshell"]["version"] == 2
        vm = gateway["openshell"]["drivers"]["vm"]
        assert vm["enable_bind_mounts"] is True
        assert vm["allow_driver_config"] is True
        assert vm["sandbox_uid"] == 1000
        assert vm["sandbox_gid"] == 1000
        assert vm["resource_admission"]["enabled"] is False

        policy = yaml.safe_load(data["agent-policy.yaml"])
        assert policy["version"] == 1
        assert "name" not in policy

        read_write = set(policy["filesystem_policy"]["read_write"])
        assert {"/dev/ptmx", "/dev/pts", "/workspace/.git-common"} <= read_write

        net_policies = policy["network_policies"]
        assert set(net_policies) == {
            "penguintech_cloud",
            "model_providers",
            "github",
            "package_registries",
        }
        all_hosts = {
            ep["host"] for block in net_policies.values() for ep in block.get("endpoints", [])
        }
        assert {
            "api.githubcopilot.com",
            "index.crates.io",
            "claude.ai",
            "chatgpt.com",
            "antigravity.google",
        } <= all_hosts
        all_binaries = {
            entry["path"] for block in net_policies.values() for entry in block.get("binaries", [])
        }
        assert any(path.endswith("/claude.exe") for path in all_binaries)
        assert any(path.endswith("/opencode") for path in all_binaries)

        bundles_doc = json.loads(data["bundles.json"])
        bundle_ids = {b["id"] for b in bundles_doc["bundles"]}
        assert bundle_ids == {"openshell-service", "openshell-app"}

    def test_deployment_and_service_security_posture(self) -> None:
        """OpenShell runs rootless with readOnlyRootFilesystem, no SA token, and ClusterIP."""
        docs = render("values.yaml", set_values={"openshell.enabled": "true"})
        dep = find(docs, "Deployment", "waddleai-openshell")
        pod_spec = dep["spec"]["template"]["spec"]
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["hostNetwork"] is False
        assert pod_spec["securityContext"]["runAsNonRoot"] is True

        main = pod_spec["containers"][0]
        assert main["securityContext"]["readOnlyRootFilesystem"] is True
        assert main["securityContext"]["allowPrivilegeEscalation"] is False
        assert main["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert main["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"

        svc = find(docs, "Service", "waddleai-openshell")
        assert svc["spec"]["type"] == "ClusterIP"


class TestOpenShellExtensionsTopology:
    """Foundation v0.8 3-container topology, UDS isolation, and Tetragon confinement."""

    def test_three_container_topology_uds_and_tetragon(self) -> None:
        """Extensions mode renders main + 2 native sidecars with isolated UDS and AF_UNIX kill."""
        docs = render(
            "values.yaml",
            set_values={
                "openshell.enabled": "true",
                "openshell.extensions.enabled": "true",
                "tetragon.forceRender": "true",
            },
        )
        dep = find(docs, "Deployment", "waddleai-openshell")
        pod_spec = dep["spec"]["template"]["spec"]
        init_containers = {c["name"]: c for c in pod_spec["initContainers"]}
        assert set(init_containers) == {"broker", "wasm-host"}
        assert len(pod_spec["containers"]) == 1

        broker = init_containers["broker"]
        wasm_host = init_containers["wasm-host"]
        main = pod_spec["containers"][0]
        assert broker["restartPolicy"] == "Always"
        assert wasm_host["restartPolicy"] == "Always"

        declared_volumes = {v["name"] for v in pod_spec["volumes"]}
        assert _EXPECTED_UDS_VOLUMES <= declared_volumes

        main_mounts = {m["name"] for m in main["volumeMounts"]}
        broker_mounts = {m["name"] for m in broker["volumeMounts"]}
        wasm_mounts = {m["name"] for m in wasm_host["volumeMounts"]}
        assert {"uds-c-native-broker", "uds-b-broker-native"} <= main_mounts
        assert not ({"uds-a-class-s", "uds-a-class-a"} & main_mounts)
        assert _EXPECTED_UDS_VOLUMES <= broker_mounts
        assert {"uds-a-class-s", "uds-a-class-a"} <= wasm_mounts
        assert not ({"uds-c-native-broker", "uds-b-broker-native", "config"} & wasm_mounts)

        wasm_env_names = [e["name"] for e in wasm_host.get("env", [])]
        for env_name in wasm_env_names:
            assert not any(tok in env_name.upper() for tok in _SECRET_SUBSTRINGS), (
                f"unexpected secret-like env var {env_name!r} on wasm-host"
            )
            assert "valueFrom" not in next(e for e in wasm_host["env"] if e["name"] == env_name)

        policy = find(docs, "TracingPolicyNamespaced", "waddleai-openshell-wasm-host-confinement")
        kprobes = {k["call"]: k for k in policy["spec"]["kprobes"]}
        assert "sys_execve" in kprobes
        assert "sys_socket" in kprobes
        socket_selector = kprobes["sys_socket"]["selectors"][0]
        assert socket_selector["matchArgs"][0]["operator"] == "NotEqual"
        assert socket_selector["matchArgs"][0]["values"] == ["1"]
        assert socket_selector["matchActions"] == [{"action": "Sigkill"}]


class TestOpenShellPdbAndGuards:
    """PDB single-replica suppression and fail-closed security guards."""

    def test_pdb_suppressed_for_single_replica_and_rendered_for_two(self) -> None:
        """Single-replica PDB never renders even when pdb.enabled=true."""
        single_docs = render(
            "values.yaml",
            set_values={
                "openshell.enabled": "true",
                "openshell.pdb.enabled": "true",
                "openshell.replicaCount": "1",
            },
        )
        assert find_optional(single_docs, "PodDisruptionBudget", "waddleai-openshell") is None

        multi_docs = render(
            "values.yaml",
            set_values={
                "openshell.enabled": "true",
                "openshell.pdb.enabled": "true",
                "openshell.replicaCount": "2",
            },
        )
        pdb = find(multi_docs, "PodDisruptionBudget", "waddleai-openshell")
        assert pdb["spec"]["minAvailable"] == 1

    @pytest.mark.parametrize(
        ("overrides", "expected_msg"),
        [
            (
                {
                    "openshell.enabled": "true",
                    "openshell.extensions.enabled": "true",
                    "openshell.extensions.podSecurity.privileged": "true",
                },
                "Privileged Split violation",
            ),
            (
                {
                    "openshell.enabled": "true",
                    "openshell.service.type": "NodePort",
                },
                "ClusterIP",
            ),
        ],
    )
    def test_fail_guards_reject_unsafe_configuration(
        self, overrides: dict[str, str], expected_msg: str
    ) -> None:
        """Helm fails loudly on privileged extensions or non-ClusterIP Service."""
        stderr = _render_expect_failure(overrides)
        assert expected_msg in stderr
