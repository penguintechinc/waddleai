"""Strict DAC v1alpha1 AgentWorkflow parser, validator, and ReactFlow codec."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections import deque
from typing import Any

from .manifest import API_VERSION, DacError, _canonical, _load_document, _reject_secrets

WORKFLOW_API_VERSION = API_VERSION
WORKFLOW_KIND = "AgentWorkflow"

_TOP_LEVEL = {"apiVersion", "kind", "metadata", "spec"}
_METADATA_FIELDS = {"name", "organization", "team", "description", "tags"}
_SPEC_FIELDS = {"mode", "runtime", "canvas", "nodes", "edges"}
_NODE_FIELDS = {"id", "type", "label", "position", "config"}
_EDGE_FIELDS = {"id", "source", "target", "sourceHandle", "targetHandle", "condition", "label"}
_CONDITION_FIELDS = {"field", "op", "value"}
_RUNTIME_FIELDS = {"image", "timeoutSeconds", "maxTokens", "mcpServers"}

VALID_NODE_TYPES: frozenset[str] = frozenset({"input", "llm", "mcp_tool", "script", "output"})
VALID_CONDITION_OPS: frozenset[str] = frozenset({"eq", "neq", "contains", "exists"})
VALID_SCRIPT_RUNTIMES: frozenset[str] = frozenset({"python3", "sh"})

_SLUG_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

MAX_SCRIPT_BYTES = 65_536
MAX_SCRIPTS_PER_WORKFLOW = 20

# Secret heuristics for custom script bodies (blocks leaked API keys, PEM keys, etc.).
_SCRIPT_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|rk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(
        r"(?i)\b(?:api_key|apikey|secret_key|password|passwd|auth_token|bearer_token)\s*=\s*['\"][^'\"]{8,}['\"]"
    ),
)


def validate_slug(slug: Any) -> str:
    """Validate a DNS-1123 workload slug and return it."""
    if not isinstance(slug, str) or not _SLUG_RE.match(slug):
        raise DacError("metadata.name must be a valid DNS-1123 slug (1-63 lowercase chars)")
    return slug


def validate_script_ref(script_ref: Any) -> str:
    """Validate a relative ``scripts/<filename>`` path without traversal or absolute segments."""
    if not isinstance(script_ref, str) or not script_ref:
        raise DacError("scriptRef must be a non-empty relative path under scripts/")
    if script_ref.startswith("/") or "\\" in script_ref or "\x00" in script_ref:
        raise DacError(f"invalid scriptRef path: {script_ref!r}")
    normalized = posixpath.normpath(script_ref)
    if normalized != script_ref or not normalized.startswith("scripts/"):
        raise DacError(f"scriptRef must stay inside scripts/: {script_ref!r}")
    parts = normalized.split("/")
    if len(parts) != 2 or parts[1] in {".", ".."} or not _SCRIPT_NAME_RE.match(parts[1]):
        raise DacError(f"invalid script filename in scriptRef: {script_ref!r}")
    return normalized


def scan_script_for_secrets(path: str, content: str) -> None:
    """Reject custom script content that appears to contain embedded secrets."""
    for pattern in _SCRIPT_SECRET_PATTERNS:
        if pattern.search(content):
            raise DacError(f"script {path!r} appears to contain an embedded secret")


def _validate_position(position: Any, node_id: str) -> dict[str, float]:
    if not isinstance(position, dict):
        raise DacError(f"node {node_id!r} position must be a mapping")
    x = position.get("x", 0)
    y = position.get("y", 0)
    if (
        isinstance(x, bool)
        or isinstance(y, bool)
        or not isinstance(x, (int, float))
        or not isinstance(y, (int, float))
    ):
        raise DacError(f"node {node_id!r} position x/y must be numbers")
    return {"x": float(x), "y": float(y)}


def _validate_node(node: Any) -> dict[str, Any]:
    if not isinstance(node, dict) or set(node) - _NODE_FIELDS:
        raise DacError("workflow node must be an object with supported fields only")
    node_id = node.get("id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise DacError("workflow node id must be a non-empty string")
    node_type = node.get("type")
    if node_type not in VALID_NODE_TYPES:
        raise DacError(f"unsupported workflow node type: {node_type!r}")
    config = node.get("config", {})
    if not isinstance(config, dict):
        raise DacError(f"node {node_id!r} config must be a mapping")
    _reject_secrets(config, path=f"spec.nodes[{node_id}].config.")

    if node_type == "script":
        validate_script_ref(config.get("scriptRef"))
        runtime = config.get("runtime", "python3")
        if runtime not in VALID_SCRIPT_RUNTIMES:
            raise DacError(f"unsupported script runtime {runtime!r} on node {node_id!r}")
        timeout_sec = config.get("timeoutSeconds", 60)
        if (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, int)
            or not (1 <= timeout_sec <= 600)
        ):
            raise DacError(
                f"script node {node_id!r} timeoutSeconds must be an integer between 1 and 600"
            )

    if node_type == "mcp_tool":
        server = config.get("server")
        tool = config.get("tool")
        if server is not None and (not isinstance(server, str) or not server.strip()):
            raise DacError(f"mcp_tool node {node_id!r} server must be a non-empty string")
        if tool is not None and (not isinstance(tool, str) or not tool.strip()):
            raise DacError(f"mcp_tool node {node_id!r} tool must be a non-empty string")

    pos = _validate_position(node.get("position", {"x": 0, "y": 0}), node_id)
    label = node.get("label")
    if label is not None and not isinstance(label, str):
        raise DacError(f"node {node_id!r} label must be a string")

    normalized: dict[str, Any] = {
        "id": node_id,
        "type": node_type,
        "label": label if label is not None else node_id,
        "position": pos,
        "config": config,
    }
    return normalized


def _validate_condition(condition: Any, edge_id: str) -> dict[str, Any] | None:
    if condition is None:
        return None
    if not isinstance(condition, dict) or set(condition) - _CONDITION_FIELDS:
        raise DacError(f"edge {edge_id!r} condition has unknown fields")
    field = condition.get("field")
    op = condition.get("op")
    if not isinstance(field, str) or not field.strip():
        raise DacError(f"edge {edge_id!r} condition.field must be a non-empty string")
    if op not in VALID_CONDITION_OPS:
        raise DacError(
            f"edge {edge_id!r} condition.op must be one of {sorted(VALID_CONDITION_OPS)}"
        )
    out: dict[str, Any] = {"field": field, "op": op}
    if op != "exists":
        if "value" not in condition:
            raise DacError(f"edge {edge_id!r} condition.value is required for op {op!r}")
        out["value"] = condition["value"]
    elif "value" in condition:
        out["value"] = condition["value"]
    return out


def _validate_edge(edge: Any, node_ids: set[str], index: int) -> dict[str, Any]:
    if not isinstance(edge, dict) or set(edge) - _EDGE_FIELDS:
        raise DacError("workflow edge must be an object with supported fields only")
    edge_id = edge.get("id") or f"edge-{index}"
    if not isinstance(edge_id, str) or not edge_id.strip():
        raise DacError("workflow edge id must be a non-empty string")
    source = edge.get("source")
    target = edge.get("target")
    if source not in node_ids or target not in node_ids:
        raise DacError(f"edge {edge_id!r} references unknown source/target node")
    if source == target:
        raise DacError(f"edge {edge_id!r} self-loop is not allowed")

    normalized: dict[str, Any] = {
        "id": edge_id,
        "source": source,
        "target": target,
    }
    for handle_key in ("sourceHandle", "targetHandle", "label"):
        val = edge.get(handle_key)
        if val is not None:
            if not isinstance(val, str):
                raise DacError(f"edge {edge_id!r} {handle_key} must be a string")
            normalized[handle_key] = val
    cond = _validate_condition(edge.get("condition"), edge_id)
    if cond is not None:
        normalized["condition"] = cond
    return normalized


def topological_order(manifest: dict[str, Any]) -> list[str]:
    """Return deterministic topological order of node IDs or raise ``DacError`` on cycles."""
    nodes = manifest["spec"]["nodes"]
    edges = manifest["spec"].get("edges", [])
    order_index = {n["id"]: idx for idx, n in enumerate(nodes)}
    in_degree = {n["id"]: 0 for n in nodes}
    adj: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    for edge in edges:
        src = edge["source"]
        dst = edge["target"]
        adj[src].append(dst)
        in_degree[dst] += 1

    roots = sorted(
        (nid for nid, deg in in_degree.items() if deg == 0),
        key=order_index.__getitem__,
    )
    queue = deque(roots)
    ordered: list[str] = []
    while queue:
        current = queue.popleft()
        ordered.append(current)
        for nxt in sorted(adj[current], key=order_index.__getitem__):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(nodes):
        raise DacError("workflow graph contains a cycle; only DAGs are supported")
    return ordered


def parse_workflow_manifest(
    raw: str | bytes | dict[str, Any], *, organization_id: str
) -> dict[str, Any]:
    """Parse and strictly validate a ``waddleai.penguintech.io/v1alpha1`` ``AgentWorkflow``."""
    document = _load_document(raw)
    if not isinstance(document, dict) or set(document) - _TOP_LEVEL:
        raise DacError("workflow manifest has unknown top-level fields")
    if document.get("apiVersion") != WORKFLOW_API_VERSION or document.get("kind") != WORKFLOW_KIND:
        raise DacError("unsupported apiVersion or kind for AgentWorkflow")
    if "prune" in document:
        raise DacError("prune is not available in v1alpha1")

    metadata = document.get("metadata")
    if not isinstance(metadata, dict) or set(metadata) - _METADATA_FIELDS:
        raise DacError("workflow metadata has unknown or invalid fields")
    slug = validate_slug(metadata.get("name"))
    if "organization" in metadata and str(metadata["organization"]) != str(organization_id):
        raise DacError("metadata.organization does not match authenticated organization")

    tags = metadata.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise DacError("metadata.tags must be a list of strings")

    spec = document.get("spec")
    if not isinstance(spec, dict) or set(spec) - _SPEC_FIELDS:
        raise DacError("workflow spec has unknown or invalid fields")
    mode = spec.get("mode", "workload")
    if mode != "workload":
        raise DacError("AgentWorkflow spec.mode must be 'workload'")

    runtime = spec.get("runtime", {})
    if not isinstance(runtime, dict) or set(runtime) - _RUNTIME_FIELDS:
        raise DacError("workflow spec.runtime has unknown fields")
    timeout = runtime.get("timeoutSeconds", 300)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not (10 <= timeout <= 1800):
        raise DacError("spec.runtime.timeoutSeconds must be an integer between 10 and 1800")
    if "maxTokens" in runtime:
        max_tokens = runtime["maxTokens"]
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
            raise DacError("spec.runtime.maxTokens must be a positive integer")

    raw_nodes = spec.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise DacError("workflow spec.nodes must be a non-empty list")

    _reject_secrets(document)

    nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_node in raw_nodes:
        norm_node = _validate_node(raw_node)
        if norm_node["id"] in seen_ids:
            raise DacError(f"duplicate workflow node id: {norm_node['id']!r}")
        seen_ids.add(norm_node["id"])
        nodes.append(norm_node)

    raw_edges = spec.get("edges", [])
    if not isinstance(raw_edges, list):
        raise DacError("workflow spec.edges must be a list")
    edges = [_validate_edge(e, seen_ids, idx) for idx, e in enumerate(raw_edges)]

    canvas = spec.get("canvas", {"viewport": {"x": 0, "y": 0, "zoom": 1.0}})
    if not isinstance(canvas, dict):
        raise DacError("workflow spec.canvas must be a mapping")

    normalized_meta: dict[str, Any] = {"name": slug}
    if "organization" in metadata:
        normalized_meta["organization"] = str(metadata["organization"])
    if "team" in metadata and metadata["team"] is not None:
        normalized_meta["team"] = str(metadata["team"])
    if "description" in metadata and metadata["description"] is not None:
        normalized_meta["description"] = str(metadata["description"])
    if tags:
        normalized_meta["tags"] = list(tags)

    normalized: dict[str, Any] = {
        "apiVersion": WORKFLOW_API_VERSION,
        "kind": WORKFLOW_KIND,
        "metadata": normalized_meta,
        "spec": {
            "mode": mode,
            "runtime": runtime,
            "canvas": canvas,
            "nodes": nodes,
            "edges": edges,
        },
    }
    topological_order(normalized)
    return normalized


def workflow_manifest_digest(manifest: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest for a normalized ``AgentWorkflow``."""
    return hashlib.sha256(_canonical(manifest).encode("utf-8")).hexdigest()


def validate_scripts_bundle(
    scripts: dict[str, dict[str, Any]] | None,
    manifest: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Validate script bundle entries against caps, path safety, and secret patterns."""
    bundle = scripts or {}
    if not isinstance(bundle, dict):
        raise DacError("scripts bundle must be a mapping")
    if len(bundle) > MAX_SCRIPTS_PER_WORKFLOW:
        raise DacError(f"at most {MAX_SCRIPTS_PER_WORKFLOW} scripts are allowed per workflow")

    normalized_bundle: dict[str, dict[str, Any]] = {}
    for raw_path, entry in bundle.items():
        rel_path = validate_script_ref(raw_path)
        if not isinstance(entry, dict):
            raise DacError(f"script entry {rel_path!r} must be a mapping")
        if entry.get("is_symlink") is True:
            raise DacError(f"symlinks are forbidden in scripts bundle: {rel_path!r}")
        content = entry.get("content")
        if not isinstance(content, str):
            raise DacError(f"script {rel_path!r} content must be a string")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_SCRIPT_BYTES:
            raise DacError(f"script {rel_path!r} exceeds {MAX_SCRIPT_BYTES} byte cap")
        runtime = entry.get("runtime", "python3")
        if runtime not in VALID_SCRIPT_RUNTIMES:
            raise DacError(f"unsupported runtime {runtime!r} for script {rel_path!r}")
        scan_script_for_secrets(rel_path, content)
        normalized_bundle[rel_path] = {
            "content": content,
            "runtime": runtime,
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }

    for node in manifest["spec"]["nodes"]:
        if node["type"] == "script":
            ref = validate_script_ref(node["config"].get("scriptRef"))
            if bundle and ref not in normalized_bundle:
                raise DacError(f"script node {node['id']!r} references missing script {ref!r}")
    return normalized_bundle


def workflow_to_reactflow(manifest: dict[str, Any]) -> dict[str, Any]:
    """Convert a normalized ``AgentWorkflow`` manifest into a ``@xyflow/react`` payload."""
    spec = manifest["spec"]
    rf_nodes = [
        {
            "id": node["id"],
            "type": node["type"],
            "position": dict(node["position"]),
            "data": {
                "label": node.get("label", node["id"]),
                "nodeType": node["type"],
                "config": json.loads(json.dumps(node.get("config", {}))),
            },
        }
        for node in spec["nodes"]
    ]
    rf_edges = [
        {
            "id": edge["id"],
            "source": edge["source"],
            "target": edge["target"],
            **({"sourceHandle": edge["sourceHandle"]} if "sourceHandle" in edge else {}),
            **({"targetHandle": edge["targetHandle"]} if "targetHandle" in edge else {}),
            **({"label": edge["label"]} if "label" in edge else {}),
            **({"data": {"condition": edge["condition"]}} if "condition" in edge else {}),
        }
        for edge in spec.get("edges", [])
    ]
    return {
        "nodes": rf_nodes,
        "edges": rf_edges,
        "viewport": spec.get("canvas", {}).get("viewport", {"x": 0, "y": 0, "zoom": 1.0}),
    }


def reactflow_to_workflow(
    graph: dict[str, Any],
    *,
    metadata: dict[str, Any],
    organization_id: str,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert a ``@xyflow/react`` payload into a validated ``AgentWorkflow`` manifest."""
    if not isinstance(graph, dict):
        raise DacError("reactflow graph must be a mapping")
    raw_nodes = graph.get("nodes", [])
    raw_edges = graph.get("edges", [])
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise DacError("reactflow nodes and edges must be lists")

    nodes = []
    for node in raw_nodes:
        if not isinstance(node, dict):
            raise DacError("reactflow node must be an object")
        raw_data = node.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        node_type = node.get("type") or data.get("nodeType")
        nodes.append(
            {
                "id": node.get("id"),
                "type": node_type,
                "label": data.get("label", node.get("id")),
                "position": node.get("position", {"x": 0, "y": 0}),
                "config": data.get("config", {}),
            }
        )

    edges = []
    for idx, edge in enumerate(raw_edges):
        if not isinstance(edge, dict):
            raise DacError("reactflow edge must be an object")
        raw_edge_data = edge.get("data")
        edge_data: dict[str, Any] = raw_edge_data if isinstance(raw_edge_data, dict) else {}
        entry: dict[str, Any] = {
            "id": edge.get("id") or f"edge-{idx}",
            "source": edge.get("source"),
            "target": edge.get("target"),
        }
        for key in ("sourceHandle", "targetHandle", "label"):
            if edge.get(key) is not None:
                entry[key] = edge[key]
        if edge_data.get("condition") is not None:
            entry["condition"] = edge_data["condition"]
        edges.append(entry)

    viewport = graph.get("viewport", {"x": 0, "y": 0, "zoom": 1.0})
    manifest = {
        "apiVersion": WORKFLOW_API_VERSION,
        "kind": WORKFLOW_KIND,
        "metadata": dict(metadata),
        "spec": {
            "mode": "workload",
            "runtime": runtime if runtime is not None else {"timeoutSeconds": 300},
            "canvas": {"viewport": viewport},
            "nodes": nodes,
            "edges": edges,
        },
    }
    return parse_workflow_manifest(manifest, organization_id=organization_id)
