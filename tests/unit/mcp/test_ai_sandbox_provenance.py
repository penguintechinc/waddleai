"""Machine and sandbox list items carry the same ``_provenance`` label as audit items.

The label tells the reader where an item came from and that its text is retrieved, not trusted.
"""

import pytest

from tests.unit.mcp.ai_sandbox_world import World, seed_world
from tests.unit.mcp.test_ai_sandbox_tools import _tools


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    monkeypatch.setenv("WADDLEAI_FLAG_MCP_V2", "1")
    monkeypatch.setenv("WADDLEAI_FLAG_AI_SANDBOX", "1")


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)


async def test_machine_items_carry_provenance(world: World) -> None:
    """Every machine item is labelled as retrieved from the machines source."""
    rows = await _tools(world).list_ai_sandbox_machines()
    assert rows["items"]
    for item in rows["items"]:
        assert item["_provenance"] == {"source": "ai_sandbox_machines", "trust_tier": "retrieved"}


async def test_sandbox_items_carry_provenance(world: World) -> None:
    """Every sandbox item is labelled as retrieved from the sandboxes source."""
    rows = await _tools(world).list_ai_sandboxes()
    assert rows["items"]
    for item in rows["items"]:
        assert item["_provenance"] == {"source": "ai_sandbox_sandboxes", "trust_tier": "retrieved"}


async def test_machine_tool_description_names_platform_and_module_version_untrusted(
    world: World,
) -> None:
    """The machine tool's description marks platform and module_version as untrusted text."""
    tool = _tools(world).list_ai_sandbox_machines
    doc = " ".join((tool.__doc__ or "").split())
    assert "platform" in doc and "module_version" in doc
    assert "untrusted" in doc
