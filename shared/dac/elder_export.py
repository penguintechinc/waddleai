"""Lossless export from WaddleAI ``AgentWorkflow`` manifests to Elder ``StreamPlaybook``."""

from __future__ import annotations

import json
from typing import Any

from .workflow_manifest import WORKFLOW_API_VERSION, WORKFLOW_KIND, topological_order

_NODE_TYPE_MAP: dict[str, tuple[str, str]] = {
    "input": ("trigger_manual", "trigger"),
    "llm": ("action_ai_prompt", "action"),
    "mcp_tool": ("action_mcp_call", "action"),
    "script": ("transform_script", "transform"),
    "output": ("action_output", "action"),
}


def export_to_elder_playbook(
    manifest: dict[str, Any],
    *,
    scripts_bundle: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert a validated ``AgentWorkflow`` manifest into an Elder ``StreamPlaybook`` bundle."""
    meta = manifest["metadata"]
    spec = manifest["spec"]
    slug = meta["name"]
    order = {node_id: idx for idx, node_id in enumerate(topological_order(manifest))}

    elder_nodes: list[dict[str, Any]] = []
    for node in spec["nodes"]:
        elder_type, category = _NODE_TYPE_MAP[node["type"]]
        config = json.loads(json.dumps(node.get("config", {})))
        if node["type"] == "script" and scripts_bundle:
            ref = config.get("scriptRef")
            if isinstance(ref, str) and ref in scripts_bundle:
                config["scriptContent"] = scripts_bundle[ref]["content"]
                config["scriptSha256"] = scripts_bundle[ref]["sha256"]

        pos = node.get("position", {"x": 0, "y": 0})
        elder_nodes.append(
            {
                "node_id": node["id"],
                "node_type": elder_type,
                "node_category": category,
                "label": node.get("label", node["id"]),
                "position_x": round(float(pos.get("x", 0))),
                "position_y": round(float(pos.get("y", 0))),
                "config": config,
                "execution_order": order[node["id"]],
                "is_enabled": True,
                "metadata_json": {
                    "waddleai_kind": WORKFLOW_KIND,
                    "apiVersion": WORKFLOW_API_VERSION,
                    "workload_slug": slug,
                    "source_node_type": node["type"],
                },
            }
        )

    elder_nodes.sort(key=lambda item: item["execution_order"])

    elder_edges: list[dict[str, Any]] = [
        {
            "edge_id": edge["id"],
            "source_node_id": edge["source"],
            "target_node_id": edge["target"],
            "source_handle": edge.get("sourceHandle"),
            "target_handle": edge.get("targetHandle"),
            "condition": edge.get("condition"),
            "label": edge.get("label"),
        }
        for edge in spec.get("edges", [])
    ]

    viewport = spec.get("canvas", {}).get("viewport", {"x": 0, "y": 0, "zoom": 1.0})
    return {
        "schema_version": "elder.streams/v1",
        "provenance": {
            "source": "waddleai",
            "apiVersion": WORKFLOW_API_VERSION,
            "kind": WORKFLOW_KIND,
            "workload_slug": slug,
        },
        "playbook": {
            "name": slug,
            "description": meta.get("description", ""),
            "status": "draft",
            "trigger_type": "manual",
            "tags": list(meta.get("tags", [])),
            "canvas_data": viewport,
        },
        "nodes": elder_nodes,
        "edges": elder_edges,
    }
