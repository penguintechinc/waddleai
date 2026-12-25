"""The machine API page's policy example matches what the server renders.

The page shows a sample input policy and the effective document rendered from it. Each block is
preceded by an HTML comment marker. This test parses both marked blocks, runs ``parse_policy`` and
``effective_document`` on the input, and compares the rendered document with the page's output: key
paths recursively, then the whole document. Editing either block, or changing what the server
renders, fails here until the page is updated.
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

from shared.ai_sandbox.document import effective_document, parse_policy

_PAGE = (
    pathlib.Path(__file__).resolve().parents[3]
    / "docs"
    / "docs-site"
    / "docs"
    / "administration"
    / "ai-sandbox-machine-api.md"
)


def _marked_block(text: str, marker: str) -> Any:
    """The JSON in the fenced block that follows the named drift-guard marker."""
    pattern = re.compile(
        re.escape(f"<!-- drift-guard: {marker} -->") + r"\n```json\n(.*?)\n```", re.DOTALL
    )
    match = pattern.search(text)
    assert match is not None, f"the page has no block marked drift-guard: {marker}"
    return json.loads(match.group(1))


def _key_paths(value: Any, prefix: str = "") -> set[str]:
    """Every dotted key path in a JSON value; list items contribute ``[]`` segments."""
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            paths |= _key_paths(child, path)
    elif isinstance(value, list):
        for item in value:
            paths |= _key_paths(item, f"{prefix}[]")
    return paths


def _page_and_rendered() -> tuple[Any, Any]:
    """The page's output block and the document the server renders from the page's input."""
    text = _PAGE.read_text(encoding="utf-8")
    sample_input = _marked_block(text, "input")
    page_output = _marked_block(text, "effective_document")
    rendered = effective_document(parse_policy(sample_input))
    return page_output, rendered


def test_page_example_keys_match_the_rendered_document() -> None:
    """Every key in the rendered document appears in the page, and nothing else does."""
    page_output, rendered = _page_and_rendered()
    assert _key_paths(page_output) == _key_paths(rendered)


def test_page_example_matches_the_rendered_document() -> None:
    """The page's output block is the whole document the server renders from its input."""
    page_output, rendered = _page_and_rendered()
    assert page_output == rendered
