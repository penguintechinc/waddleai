"""The AI sandbox and agent hooks are independent: neither imports the other; each flag works alone.

The product requires that either feature can be deployed without the other. Four checks read the
source and fail on any import edge between the two:

* the AST edge checks discover every sandbox file and every hooks file by path, so a new file
  under ``shared``, ``services`` or ``proxy`` is covered without editing a list;
* the package check fails when a ``shared`` package ``__init__`` re-exports hook code;
* a fresh interpreter imports the sandbox package and the MCP sandbox adapter and must load no
  hook module.

Accepted edge: ``models_sqlalchemy.py`` registers all ORM models, so ``api/v1/hooks.py`` loads
``models_ai_sandbox`` through it. The static checks do not follow that edge because
``models_sqlalchemy`` is not a sandbox file, and the fresh-interpreter probe does not load it.

``shared/mcp/adapters.py`` and ``shared/mcp/tools.py`` are not classified as either side (neither
path has ``ai_sandbox`` or a hooks name), so the static checks do not read them. ``adapters.py``
imports ``shared.mcp.ai_sandbox_guard`` for its org/team delete guard (line 26). That is a
sandbox-side import and reaches no hooks module.

The last tests run the real HTTP routes and the MCP sandbox read with only one feature flag on.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

from shared.mcp.ai_sandbox_adapter import DbAiSandboxAdminService
from shared.mcp.tools import AdminTools, ToolContext
from tests.unit.management.ai_sandbox_agent_helpers import _sync
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401 -- registers fixtures
    _GLOBAL_DOC,
    _admin,
    _enroll,
    _issue_enrollment_token,
    _put,
    rm_headers,
)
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
_SOURCE_ROOTS = ("shared", "services", "proxy")

#: Each prefix must match at least one discovered sandbox file, and the same for hooks.
_SANDBOX_GROUPS = (
    "shared/ai_sandbox/",
    "shared/mcp/ai_sandbox_",
    "services/management/app/api/v1/ai_sandbox_",
    "services/management/app/api/v1/_ai_sandbox_common",
    "services/management/app/models_ai_sandbox",
)
_HOOK_GROUPS = (
    "services/management/app/api/v1/hooks",
    "services/management/app/api/v1/hook_",
    "shared/security/hooks_",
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


def _rel(path: Path) -> str:
    return path.relative_to(_REPO).as_posix()


def _all_sources() -> list[Path]:
    found: list[Path] = []
    for root in _SOURCE_ROOTS:
        for path in sorted((_REPO / root).rglob("*.py")):
            if "__pycache__" not in path.parts:
                found.append(path)
    return found


def _is_sandbox(path: Path) -> bool:
    return "ai_sandbox" in _rel(path)


def _is_hook(path: Path) -> bool:
    stem = path.stem
    return stem == "hooks" or stem.startswith(("hooks_", "hook_")) or "hooks" in path.parent.parts


def _sandbox_files() -> list[Path]:
    files = [p for p in _all_sources() if _is_sandbox(p)]
    assert files, "no sandbox source files discovered"
    return files


def _hook_files() -> list[Path]:
    files = [p for p in _all_sources() if _is_hook(p) and not _is_sandbox(p)]
    assert files, "no hook source files discovered"
    return files


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(_REPO).with_suffix("").parts)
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


def _edges(sources: list[Path], targets: list[Path]) -> list[str]:
    target_modules = {_module_name(p) for p in targets}
    offending: list[str] = []
    for path in sources:
        for imported in sorted(_imported_modules(path)):
            if _touches(imported, target_modules):
                offending.append(f"{_module_name(path)} imports {imported}")
    return offending


def _group_hits(files: list[Path], prefixes: tuple[str, ...]) -> dict[str, list[str]]:
    rels = [_rel(p) for p in files]
    return {prefix: [r for r in rels if r.startswith(prefix)] for prefix in prefixes}


def test_every_expected_group_is_discovered() -> None:
    """Both sides and every expected group are non-empty, so the edge checks cannot pass."""
    for prefix, hits in _group_hits(_sandbox_files(), _SANDBOX_GROUPS).items():
        assert hits, f"no sandbox file under {prefix}"
    for prefix, hits in _group_hits(_hook_files(), _HOOK_GROUPS).items():
        assert hits, f"no hook file under {prefix}"


def test_no_sandbox_file_imports_hooks() -> None:
    """No sandbox file imports a hooks file."""
    assert _edges(_sandbox_files(), _hook_files()) == []


def test_no_hook_file_imports_sandbox() -> None:
    """No hooks file imports a sandbox file."""
    assert _edges(_hook_files(), _sandbox_files()) == []


def test_shared_package_inits_do_not_reexport_hooks() -> None:
    """A hooks re-export in a shared package ``__init__`` (e.g. shared/security) is a cross-edge."""
    inits = [p for p in (_REPO / "shared").rglob("__init__.py") if "__pycache__" not in p.parts]
    assert inits, "no shared package __init__ files found"
    hook_modules = {_module_name(p) for p in _hook_files()}
    offending = [
        f"{_rel(p)} imports {imported}"
        for p in inits
        for imported in sorted(_imported_modules(p))
        if _touches(imported, hook_modules)
    ]
    assert offending == []


_PROBE = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
# Offline tokenizer shim, present only in the local test setup; CI has real tiktoken.
try:
    import fake_tiktoken_plugin  # noqa: F401
except ImportError:
    pass
hook_modules = json.loads(sys.argv[2])
sandbox_modules = json.loads(sys.argv[3])
for name in ("shared.ai_sandbox", "shared.mcp.ai_sandbox_adapter", *sandbox_modules):
    importlib.import_module(name)
loaded = sorted(
    m for m in sys.modules
    if m in hook_modules or any(m.startswith(h + ".") for h in hook_modules)
)
print(json.dumps(loaded))
"""


def test_fresh_interpreter_loads_no_hook_module() -> None:
    """A clean process that imports every sandbox module loads no discovered hook module.

    The probe imports the sandbox package, the MCP sandbox adapter and every sandbox source file
    under services, including the ``api/v1/ai_sandbox_*`` route modules. The route modules are
    imported through the application package, so the check covers any hook import that a
    sandbox route reaches through a neutral helper. Parent-package initialisation loads no
    hooks module today, so no baseline subtraction is needed. If a future change makes package
    initialisation load one, compare against a parent-package-only baseline instead.
    The subprocess inherits the environment, so the tokenizer shim on PYTHONPATH applies.
    """
    hook_modules = sorted(_module_name(p) for p in _hook_files())
    sandbox_modules = sorted(
        _module_name(p)
        for p in _sandbox_files()
        if "alembic" not in p.parts
        and all(part.isidentifier() for part in _module_name(p).split("."))
    )
    assert any(".api.v1.ai_sandbox_" in m for m in sandbox_modules), "no route modules found"
    result = subprocess.run(  # noqa: S603 -- fixed argv, the running interpreter, no shell
        [
            sys.executable,
            "-c",
            _PROBE,
            str(_REPO),
            json.dumps(hook_modules),
            json.dumps(sandbox_modules),
        ],
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        check=False,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []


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


async def test_sandbox_flag_alone_runs_policy_enroll_sync_and_mcp_read(
    real_db_client,  # noqa: F811
    team_headers,  # noqa: F811
    team_world,
    rm_headers,  # noqa: F811
    monkeypatch,
) -> None:
    """Sandbox ON, hooks OFF: policy PUT, enroll, sync and one MCP sandbox read all work."""
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AGENT_HOOKS", "0")
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    client = real_db_client

    body = {"scope_type": "global", "document": _GLOBAL_DOC}
    put = await _put(client, _admin(team_headers), body)
    assert put.status_code == 201, await put.get_data()

    token = await _issue_enrollment_token(client, rm_headers())
    enrolled = await _enroll(client, token)
    assert enrolled.status_code == 201, await enrolled.get_data()
    credential = (await enrolled.get_json())["data"]["credential"]

    synced = await _sync(client, credential)
    assert synced.status_code == 200, await synced.get_data()

    ctx = ToolContext(
        org_id=team_world.org["a"],
        user_uuid="7",
        session_id="sess-1",
        workspace_hint=None,
        scopes=frozenset(),
        authenticated_at=time.time(),
    )
    tools = AdminTools(
        ctx,
        usage=AsyncMock(),
        config=AsyncMock(),
        ai_sandbox=DbAiSandboxAdminService(team_world.db),
    )
    listed = await tools.list_ai_sandbox_policies()
    assert listed is not None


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
