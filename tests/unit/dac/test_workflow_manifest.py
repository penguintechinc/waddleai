"""Unit tests for ``shared.dac.workflow_manifest`` and ``parse_any_manifest``."""

from __future__ import annotations

import pytest

from shared.dac.manifest import DacError, parse_any_manifest
from shared.dac.workflow_manifest import (
    MAX_SCRIPT_BYTES,
    MAX_SCRIPTS_PER_WORKFLOW,
    parse_workflow_manifest,
    reactflow_to_workflow,
    topological_order,
    validate_script_ref,
    validate_scripts_bundle,
    workflow_manifest_digest,
    workflow_to_reactflow,
)


def _sample_yaml() -> str:
    """Return a valid 5-node AgentWorkflow YAML manifest."""
    return """
apiVersion: waddleai.penguintech.io/v1alpha1
kind: AgentWorkflow
metadata:
  name: triage-issue-bot
  organization: "42"
  description: Triage incoming issues
  tags:
    - triage
    - support
spec:
  mode: workload
  runtime:
    timeoutSeconds: 300
    maxTokens: 4096
  canvas:
    viewport:
      x: 10
      y: 20
      zoom: 1.0
  nodes:
    - id: n-in
      type: input
      label: Input
      position: {x: 0, y: 100}
      config:
        fields: [prompt]
    - id: n-llm
      type: llm
      label: Classify
      position: {x: 200, y: 100}
      config:
        model: granite-4.0
        temperature: 0.2
    - id: n-mcp
      type: mcp_tool
      label: Lookup
      position: {x: 400, y: 40}
      config:
        server: elder
        tool: search_issues
    - id: n-script
      type: script
      label: Format
      position: {x: 400, y: 180}
      config:
        runtime: python3
        scriptRef: scripts/format_summary.py
        timeoutSeconds: 30
    - id: n-out
      type: output
      label: Output
      position: {x: 650, y: 100}
      config:
        format: json
  edges:
    - id: e1
      source: n-in
      target: n-llm
    - id: e2
      source: n-llm
      target: n-mcp
      condition:
        field: needs_lookup
        op: eq
        value: true
    - id: e3
      source: n-llm
      target: n-script
      sourceHandle: branch-a
      targetHandle: stdin
    - id: e4
      source: n-mcp
      target: n-out
    - id: e5
      source: n-script
      target: n-out
"""


def test_parse_workflow_manifest_valid_and_deterministic_digest() -> None:
    """Valid 5-node DAG parses, topologically sorts, and hashes deterministically."""
    first = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    second = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    assert workflow_manifest_digest(first) == workflow_manifest_digest(second)
    order = topological_order(first)
    assert order[0] == "n-in"
    assert order[-1] == "n-out"
    assert order.index("n-llm") < order.index("n-mcp")
    assert order.index("n-llm") < order.index("n-script")


def test_parse_any_manifest_dispatches_both_kinds() -> None:
    """``parse_any_manifest`` handles both WaddleAIConfiguration and AgentWorkflow."""
    wf = parse_any_manifest(_sample_yaml(), organization_id="42")
    assert wf["kind"] == "AgentWorkflow"

    cfg = parse_any_manifest(
        {
            "apiVersion": "waddleai.penguintech.io/v1alpha1",
            "kind": "WaddleAIConfiguration",
            "metadata": {"name": "cfg", "organization": "42"},
            "spec": {"backends": [{"name": "local", "type": "ollama"}]},
        },
        organization_id="42",
    )
    assert cfg["kind"] == "WaddleAIConfiguration"


def test_parse_workflow_rejects_cycles_and_self_loops() -> None:
    """Cycles and self-loops are rejected at parse time."""
    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest["spec"]["edges"].append({"id": "cycle", "source": "n-out", "target": "n-in"})
    with pytest.raises(DacError, match="cycle"):
        parse_workflow_manifest(manifest, organization_id="42")

    manifest2 = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest2["spec"]["edges"].append({"id": "self", "source": "n-in", "target": "n-in"})
    with pytest.raises(DacError, match="self-loop"):
        parse_workflow_manifest(manifest2, organization_id="42")


def test_parse_workflow_rejects_yaml_aliases_secrets_cross_org_and_bad_slug() -> None:
    """Aliases, inline secrets, cross-org metadata, and invalid slugs raise DacError."""
    alias_yaml = _sample_yaml() + "\n# alias test"
    with pytest.raises(DacError, match="anchor|alias"):
        parse_workflow_manifest(
            "apiVersion: waddleai.penguintech.io/v1alpha1\n"
            "kind: AgentWorkflow\n"
            "metadata: {name: &n valid-slug}\n"
            "spec: {mode: workload, nodes: [{id: *n, type: input, "
            "position: {x: 0, y: 0}, config: {}}]}\n",
            organization_id="42",
        )
    assert "alias test" in alias_yaml

    non_int_tokens = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    non_int_tokens["spec"]["runtime"]["maxTokens"] = "sk-secret-pretend"
    with pytest.raises(DacError, match="positive integer"):
        parse_workflow_manifest(non_int_tokens, organization_id="42")

    node_tokens = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    node_tokens["spec"]["nodes"][1]["config"]["maxTokens"] = "sk-secret-pretend"
    with pytest.raises(DacError, match="inline secret"):
        parse_workflow_manifest(node_tokens, organization_id="42")

    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest["metadata"]["organization"] = "999"
    with pytest.raises(DacError, match="organization"):
        parse_workflow_manifest(manifest, organization_id="42")

    bad_slug = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    bad_slug["metadata"]["name"] = "Invalid_Slug!"
    with pytest.raises(DacError, match="slug"):
        parse_workflow_manifest(bad_slug, organization_id="42")

    with_secret = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    with_secret["spec"]["nodes"][1]["config"]["api_key"] = "secret-val"
    with pytest.raises(DacError, match="inline secret"):
        parse_workflow_manifest(with_secret, organization_id="42")


@pytest.mark.parametrize(
    "bad_ref",
    [
        "../secrets.py",
        "scripts/../evil.py",
        "/etc/passwd",
        "scripts/sub/nested.py",
        "other/run.py",
        "scripts/bad name.py",
        "",
    ],
)
def test_validate_script_ref_rejects_traversal_and_unsafe_paths(bad_ref: str) -> None:
    """Path traversal, absolute paths, and nested directories are blocked."""
    with pytest.raises(DacError):
        validate_script_ref(bad_ref)


def test_validate_scripts_bundle_enforces_caps_symlinks_and_secrets() -> None:
    """Bundle validation rejects symlinks, oversized files, >20 scripts, and secrets."""
    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    good = validate_scripts_bundle(
        {"scripts/format_summary.py": {"content": "print('ok')\n", "runtime": "python3"}},
        manifest,
    )
    assert "scripts/format_summary.py" in good
    assert len(good["scripts/format_summary.py"]["sha256"]) == 64

    with pytest.raises(DacError, match="symlink"):
        validate_scripts_bundle(
            {"scripts/format_summary.py": {"content": "ok", "is_symlink": True}},
            manifest,
        )

    with pytest.raises(DacError, match="byte cap"):
        validate_scripts_bundle(
            {"scripts/format_summary.py": {"content": "a" * (MAX_SCRIPT_BYTES + 1)}},
            manifest,
        )

    too_many = {
        f"scripts/s{i}.py": {"content": "x = 1\n", "runtime": "python3"}
        for i in range(MAX_SCRIPTS_PER_WORKFLOW + 1)
    }
    with pytest.raises(DacError, match="at most"):
        validate_scripts_bundle(too_many, manifest)

    synthetic_secret = "ghp_" + ("0" * 28)
    with pytest.raises(DacError, match="embedded secret"):
        validate_scripts_bundle(
            {
                "scripts/format_summary.py": {
                    "content": f"KEY = '{synthetic_secret}'\n",
                    "runtime": "python3",
                }
            },
            manifest,
        )

    with pytest.raises(DacError, match="missing script"):
        validate_scripts_bundle(
            {"scripts/other.py": {"content": "x = 1\n", "runtime": "python3"}},
            manifest,
        )


def test_reactflow_round_trip_preserves_graph_and_handles() -> None:
    """``workflow_to_reactflow`` and ``reactflow_to_workflow`` preserve nodes, edges, viewport."""
    original = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    rf = workflow_to_reactflow(original)
    assert len(rf["nodes"]) == 5
    assert len(rf["edges"]) == 5
    assert rf["viewport"] == {"x": 10, "y": 20, "zoom": 1.0}

    round_tripped = reactflow_to_workflow(
        rf,
        metadata=original["metadata"],
        organization_id="42",
        runtime=original["spec"]["runtime"],
    )
    assert workflow_manifest_digest(round_tripped) == workflow_manifest_digest(original)


def test_invalid_edge_conditions_and_node_configs_raise() -> None:
    """Invalid node types, missing condition values, and bad runtimes fail loudly."""
    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest["spec"]["nodes"][0]["type"] = "arbitrary_eval"
    with pytest.raises(DacError, match="unsupported workflow node type"):
        parse_workflow_manifest(manifest, organization_id="42")

    manifest2 = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest2["spec"]["edges"][1]["condition"] = {"field": "x", "op": "eval_js", "value": "1"}
    with pytest.raises(DacError, match="condition.op"):
        parse_workflow_manifest(manifest2, organization_id="42")

    manifest3 = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest3["spec"]["nodes"][3]["config"]["runtime"] = "ruby"
    with pytest.raises(DacError, match="unsupported script runtime"):
        parse_workflow_manifest(manifest3, organization_id="42")


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
        (lambda d: d.update({"unknown": 1}), "top-level"),
        (lambda d: d.update({"kind": "Other"}), "unsupported apiVersion"),
        (lambda d: d.update({"prune": True}), "top-level"),
        (lambda d: d["metadata"].update({"bad": 1}), "metadata"),
        (lambda d: d["metadata"].update({"tags": "not-a-list"}), "metadata.tags"),
        (lambda d: d["spec"].update({"unknown": 1}), "spec"),
        (lambda d: d["spec"].update({"mode": "chat"}), "spec.mode"),
        (lambda d: d["spec"]["runtime"].update({"unknown": 1}), "spec.runtime"),
        (lambda d: d["spec"]["runtime"].update({"timeoutSeconds": 9999}), "timeoutSeconds"),
        (lambda d: d["spec"].update({"nodes": []}), "non-empty"),
        (lambda d: d["spec"].update({"edges": "bad"}), "edges must be a list"),
        (lambda d: d["spec"].update({"canvas": "bad"}), "canvas must be a mapping"),
        (lambda d: d["spec"]["nodes"][0].update({"extra": 1}), "supported fields"),
        (lambda d: d["spec"]["nodes"][0].update({"id": ""}), "node id"),
        (lambda d: d["spec"]["nodes"][0].update({"config": "bad"}), "config must be a mapping"),
        (lambda d: d["spec"]["nodes"][0].update({"position": "bad"}), "position must be"),
        (lambda d: d["spec"]["nodes"][0].update({"position": {"x": True, "y": 0}}), "numbers"),
        (lambda d: d["spec"]["nodes"][0].update({"label": 123}), "label must be"),
        (lambda d: d["spec"]["nodes"].append({"id": "n-in", "type": "input"}), "duplicate"),
        (lambda d: d["spec"]["nodes"][3]["config"].update({"timeoutSeconds": 0}), "timeoutSeconds"),
        (lambda d: d["spec"]["nodes"][2]["config"].update({"server": ""}), "server"),
        (lambda d: d["spec"]["nodes"][2]["config"].update({"tool": ""}), "tool"),
        (lambda d: d["spec"]["edges"][0].update({"extra": 1}), "supported fields"),
        (lambda d: d["spec"]["edges"][0].update({"id": "   "}), "edge id"),
        (lambda d: d["spec"]["edges"][0].update({"target": "missing"}), "unknown source/target"),
        (lambda d: d["spec"]["edges"][0].update({"label": 42}), "must be a string"),
        (lambda d: d["spec"]["edges"][1].update({"condition": {"x": 1}}), "unknown fields"),
        (
            lambda d: d["spec"]["edges"][1].update({"condition": {"field": "", "op": "exists"}}),
            "condition.field",
        ),
        (
            lambda d: d["spec"]["edges"][1].update({"condition": {"field": "ok", "op": "eq"}}),
            "condition.value",
        ),
    ],
)
def test_parse_workflow_validation_matrix(mutator, pattern: str) -> None:
    """Every malformed manifest branch fails loudly with a descriptive DacError."""
    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    mutator(manifest)
    with pytest.raises(DacError, match=pattern):
        parse_workflow_manifest(manifest, organization_id="42")


def test_optional_metadata_exists_condition_and_bundle_errors() -> None:
    """Exercise optional team/description removal, ``exists`` condition, and bundle edge cases."""
    manifest = parse_workflow_manifest(_sample_yaml(), organization_id="42")
    manifest["metadata"]["team"] = "team-1"
    manifest["metadata"].pop("tags", None)
    manifest["metadata"].pop("description", None)
    manifest["spec"]["edges"][1]["condition"] = {"field": "summary", "op": "exists", "value": True}
    parsed = parse_workflow_manifest(manifest, organization_id="42")
    assert parsed["metadata"]["team"] == "team-1"

    with pytest.raises(DacError, match="mapping"):
        validate_scripts_bundle("bad", parsed)  # type: ignore[arg-type]
    with pytest.raises(DacError, match="mapping"):
        validate_scripts_bundle({"scripts/a.py": "bad"}, parsed)  # type: ignore[dict-item]
    with pytest.raises(DacError, match="string"):
        validate_scripts_bundle({"scripts/a.py": {"content": 123}}, parsed)
    with pytest.raises(DacError, match="runtime"):
        validate_scripts_bundle({"scripts/a.py": {"content": "x", "runtime": "perl"}}, parsed)

    with pytest.raises(DacError, match="mapping"):
        reactflow_to_workflow("bad", metadata={"name": "wf"}, organization_id="42")  # type: ignore[arg-type]
    with pytest.raises(DacError, match="lists"):
        reactflow_to_workflow(
            {"nodes": "bad", "edges": []}, metadata={"name": "wf"}, organization_id="42"
        )
    with pytest.raises(DacError, match="object"):
        reactflow_to_workflow(
            {"nodes": ["bad"], "edges": []}, metadata={"name": "wf"}, organization_id="42"
        )
    with pytest.raises(DacError, match="object"):
        reactflow_to_workflow(
            {"nodes": [], "edges": ["bad"]}, metadata={"name": "wf"}, organization_id="42"
        )

    with pytest.raises(DacError, match="mapping"):
        parse_any_manifest("- item", organization_id="42")
