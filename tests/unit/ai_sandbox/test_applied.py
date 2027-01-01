"""The shared helpers that tell which policy a machine has applied.

These are pure: no database, no HTTP. The management and MCP surfaces both call them, and the
sync route hashes its layers through the same ``layers_etag``, so the three cannot disagree.
"""

import json

from shared.ai_sandbox import (
    effective_document,
    merge_policies,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.applied import etag_from_stored, layers_etag, policy_current

_GLOBAL = {"version": 1, "resources": {"cpus": 4}}
_ORG = {"version": 1, "resources": {"mem_mib": 2048}}


def test_layers_etag_is_the_sync_formula() -> None:
    """layers_etag hashes the merged, effective document exactly as the sync route did."""
    layers = [parse_policy(_GLOBAL), parse_policy(_ORG)]
    expected = policy_etag(effective_document(merge_policies(layers)))
    assert layers_etag(layers) == expected


def test_layers_etag_changes_when_a_layer_tightens() -> None:
    """Adding a layer that narrows a field changes the digest."""
    before = layers_etag([parse_policy(_GLOBAL)])
    after = layers_etag([parse_policy(_GLOBAL), parse_policy(_ORG)])
    assert before != after


def test_etag_from_stored_decodes_text_and_matches_layers_etag() -> None:
    """A JSON column returned as text is decoded before parsing."""
    stored = [json.dumps(_GLOBAL), _ORG]
    assert etag_from_stored(stored) == layers_etag([parse_policy(_GLOBAL), parse_policy(_ORG)])


def test_etag_from_stored_is_none_when_any_document_is_invalid() -> None:
    """An unparseable stored document yields None, never an exception and never a skipped layer."""
    assert etag_from_stored([_GLOBAL, {"version": 1, "not_a_field": True}]) is None
    assert etag_from_stored(['{"version": 1, "not_a_field": true}']) is None
    assert etag_from_stored(["not json"]) is None


def test_etag_from_stored_with_no_layers_is_the_empty_policy_digest() -> None:
    """No stored layers at all still has an effective policy, the empty one."""
    assert etag_from_stored([]) == layers_etag([])


def test_policy_current_truth_table() -> None:
    """True on equal, False on different, None whenever either side or revocation is missing."""
    assert policy_current("a" * 64, "a" * 64, revoked=False) is True
    assert policy_current("a" * 64, "b" * 64, revoked=False) is False
    assert policy_current(None, "b" * 64, revoked=False) is None
    assert policy_current("a" * 64, None, revoked=False) is None
    assert policy_current(None, None, revoked=False) is None
    assert policy_current("a" * 64, "a" * 64, revoked=True) is None
