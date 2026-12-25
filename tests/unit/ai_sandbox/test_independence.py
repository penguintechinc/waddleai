"""The AI sandbox and agent hooks are independent: neither imports the other; each flag works alone.

The product requires that either feature can be deployed without the other. The first tests read
the source with ``ast`` and fail on any import edge between the two. The last tests run the real
HTTP routes with only one feature flag on.
"""

from __future__ import annotations

import ast
import glob
from pathlib import Path

from tests.unit.management.conftest import (  # noqa: F401 -- registers fixtures
    _credential_encryption_key,
    flask_app,
    mint_token,
)
from tests.unit.management.team_fixtures import (  # noqa: F401 -- registers fixtures
    real_db_client,
    team_headers,
)

_REPO = Path(__file__).resolve().parents[3]

_SANDBOX_GLOBS = (
    "shared/ai_sandbox/*.py",
    "shared/mcp/ai_sandbox_*.py",
    "services/management/app/api/v1/ai_sandbox_*.py",
    "services/management/app/api/v1/_ai_sandbox_common.py",
    "services/management/app/models_ai_sandbox.py",
)

_HOOK_GLOBS = (
    "services/management/app/api/v1/hooks.py",
    "services/management/app/api/v1/hook_rules.py",
    "services/management/app/api/v1/hook_metrics.py",
    "shared/security/hooks_*.py",
)

_SANDBOX_POLICIES = "/api/v1/ai-sandbox/policies"
_HOOK_EVALUATE = "/api/v1/hooks/evaluate"
_HOOKS_OFF_REASON = "agent hooks disabled"
_EVALUATE_BODY = {
    "hook_version": "1",
    "ecosystem": "claude-code",
    "event": "pre_tool_use",
    "tool_name": "Bash",
    "tool_input": {},
}


def _files(globs: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for pattern in globs:
        found.extend(Path(p) for p in sorted(glob.glob(str(_REPO / pattern))))
    assert found, f"no source files match {globs}"
    return found


def _module_name(path: Path) -> str:
    rel = path.relative_to(_REPO).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported_modules(path: Path) -> set[str]:
    """Every absolute module name the file imports, with relative imports resolved."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = _module_name(path).split(".")
    if path.name != "__init__.py":
        package = package[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                target = ".".join(base + ([node.module] if node.module else []))
            else:
                target = node.module or ""
            names.add(target)
            names.update(f"{target}.{alias.name}" for alias in node.names)
    return names


def _touches(imported: str, modules: set[str]) -> bool:
    return any(imported == m or imported.startswith(m + ".") for m in modules)


def _edges(source_globs: tuple[str, ...], target_globs: tuple[str, ...]) -> list[str]:
    targets = {_module_name(p) for p in _files(target_globs)}
    offending: list[str] = []
    for path in _files(source_globs):
        for imported in sorted(_imported_modules(path)):
            if _touches(imported, targets):
                offending.append(f"{_module_name(path)} imports {imported}")
    return offending


def test_no_cross_imports() -> None:
    """No sandbox file imports a hooks file, and no hooks file imports a sandbox file."""
    assert _edges(_SANDBOX_GLOBS, _HOOK_GLOBS) == []
    assert _edges(_HOOK_GLOBS, _SANDBOX_GLOBS) == []


async def test_sandbox_flag_alone_serves_sandbox_and_hooks_take_off_path(
    real_db_client,  # noqa: F811
    team_headers,  # noqa: F811
    monkeypatch,
) -> None:
    """Sandbox ON, hooks OFF: sandbox policies answer 200 and hook evaluation takes its off path."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AGENT_HOOKS", "0")
    headers = team_headers("boss")

    policies = await real_db_client.get(_SANDBOX_POLICIES, headers=headers)
    assert policies.status_code == 200

    evaluated = await real_db_client.post(_HOOK_EVALUATE, headers=headers, json=_EVALUATE_BODY)
    assert evaluated.status_code == 200
    assert (await evaluated.get_json())["reason"] == _HOOKS_OFF_REASON


async def test_hooks_flag_alone_leaves_sandbox_off(
    real_db_client,  # noqa: F811
    team_headers,  # noqa: F811
    monkeypatch,
) -> None:
    """Hooks ON, sandbox OFF: sandbox policies answer 404 and hook evaluation runs its real path."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "0")
    monkeypatch.setenv("WADDLEAI_FLAG_AGENT_HOOKS", "1")
    headers = team_headers("boss")

    policies = await real_db_client.get(_SANDBOX_POLICIES, headers=headers)
    assert policies.status_code == 404

    evaluated = await real_db_client.post(_HOOK_EVALUATE, headers=headers, json=_EVALUATE_BODY)
    assert evaluated.status_code == 200
    assert (await evaluated.get_json())["reason"] != _HOOKS_OFF_REASON
