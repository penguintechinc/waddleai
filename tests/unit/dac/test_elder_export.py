"""Unit tests for ``shared.dac.elder_export``."""

from __future__ import annotations

from shared.dac.elder_export import export_to_elder_playbook
from shared.dac.workflow_manifest import parse_workflow_manifest, validate_scripts_bundle


def test_export_to_elder_playbook_maps_all_nodes_edges_and_scripts() -> None:
    """Export maps all 5 node types, topological order, edge handles, and bundled scripts."""
    manifest = parse_workflow_manifest(
        {
            "apiVersion": "waddleai.penguintech.io/v1alpha1",
            "kind": "AgentWorkflow",
            "metadata": {
                "name": "elder-sync-sample",
                "organization": "7",
                "description": "Sample export",
                "tags": ["ai", "triage"],
            },
            "spec": {
                "mode": "workload",
                "canvas": {"viewport": {"x": 5, "y": 15, "zoom": 1.2}},
                "nodes": [
                    {
                        "id": "start",
                        "type": "input",
                        "label": "Start",
                        "position": {"x": 10.4, "y": 20.6},
                        "config": {"fields": ["prompt"]},
                    },
                    {
                        "id": "think",
                        "type": "llm",
                        "label": "Reason",
                        "position": {"x": 120, "y": 20},
                        "config": {"model": "granite-4.0"},
                    },
                    {
                        "id": "tool",
                        "type": "mcp_tool",
                        "label": "Fetch",
                        "position": {"x": 240, "y": 20},
                        "config": {"server": "elder", "tool": "get_issue"},
                    },
                    {
                        "id": "prep",
                        "type": "script",
                        "label": "Format",
                        "position": {"x": 360, "y": 20},
                        "config": {"runtime": "python3", "scriptRef": "scripts/prep.py"},
                    },
                    {
                        "id": "done",
                        "type": "output",
                        "label": "Done",
                        "position": {"x": 480, "y": 20},
                        "config": {"format": "json"},
                    },
                ],
                "edges": [
                    {"id": "e1", "source": "start", "target": "think"},
                    {
                        "id": "e2",
                        "source": "think",
                        "target": "tool",
                        "sourceHandle": "out",
                        "targetHandle": "in",
                        "condition": {"field": "ok", "op": "eq", "value": True},
                        "label": "When ok",
                    },
                    {"id": "e3", "source": "tool", "target": "prep"},
                    {"id": "e4", "source": "prep", "target": "done"},
                ],
            },
        },
        organization_id="7",
    )
    scripts = validate_scripts_bundle(
        {"scripts/prep.py": {"content": "def run(x):\n    return x\n", "runtime": "python3"}},
        manifest,
    )
    exported = export_to_elder_playbook(manifest, scripts_bundle=scripts)

    assert exported["schema_version"] == "elder.streams/v1"
    assert exported["playbook"]["name"] == "elder-sync-sample"
    assert exported["playbook"]["canvas_data"] == {"x": 5, "y": 15, "zoom": 1.2}
    assert exported["playbook"]["trigger_type"] == "manual"
    assert exported["playbook"]["tags"] == ["ai", "triage"]

    nodes = exported["nodes"]
    assert [n["node_id"] for n in nodes] == ["start", "think", "tool", "prep", "done"]
    assert [n["node_type"] for n in nodes] == [
        "trigger_manual",
        "action_ai_prompt",
        "action_mcp_call",
        "transform_script",
        "action_output",
    ]
    assert [n["node_category"] for n in nodes] == [
        "trigger",
        "action",
        "action",
        "transform",
        "action",
    ]
    assert [n["execution_order"] for n in nodes] == [0, 1, 2, 3, 4]
    assert nodes[0]["position_x"] == 10
    assert nodes[0]["position_y"] == 21
    assert nodes[3]["config"]["scriptContent"] == "def run(x):\n    return x\n"
    assert len(nodes[3]["config"]["scriptSha256"]) == 64

    edges = exported["edges"]
    assert len(edges) == 4
    assert edges[1]["source_handle"] == "out"
    assert edges[1]["target_handle"] == "in"
    assert edges[1]["condition"] == {"field": "ok", "op": "eq", "value": True}
    assert edges[1]["label"] == "When ok"
