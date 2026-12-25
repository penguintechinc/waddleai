"""One merge per request: the document and its etag come from the same merge."""

from __future__ import annotations

import pytest

from shared.ai_sandbox import applied
from shared.ai_sandbox.applied import effective_and_etag, layers_etag
from shared.ai_sandbox.document import effective_document, parse_policy, policy_etag
from shared.ai_sandbox.merge import merge_policies


def _layers() -> list:
    """Two small layers: a host list and a path list."""
    return [
        parse_policy({"version": 1, "network": {"endpoints": [{"host": "a.com", "port": 443}]}}),
        parse_policy({"version": 1, "filesystem": {"read_write": ["/work"]}}),
    ]


def test_document_and_etag_match_the_separate_formulas() -> None:
    """The etag value is unchanged: it is the policy etag of the effective document."""
    layers = _layers()
    document, etag = effective_and_etag(layers)
    assert document == effective_document(merge_policies(layers))
    assert etag == policy_etag(document)
    assert etag == layers_etag(layers)


def test_effective_and_etag_merges_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that needs both values must not merge the layers twice."""
    calls = 0
    real = applied.merge_policies

    def counting(layers: object) -> object:
        """Count merges and delegate."""
        nonlocal calls
        calls += 1
        return real(layers)  # type: ignore[arg-type]

    monkeypatch.setattr(applied, "merge_policies", counting)
    effective_and_etag(_layers())
    assert calls == 1
