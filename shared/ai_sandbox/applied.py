"""Which policy a machine has applied, judged by one shared etag formula.

The sync route, the policy effective route and both machine lists hash the merged policy
through ``layers_etag``, so a machine that applies the etag it was synced with is current on
every surface. Pure: no database, no HTTP. ``shared/`` must not import ``services/``.
"""

import json
from collections.abc import Sequence
from typing import Any

from shared.ai_sandbox.document import (
    PolicyError,
    SandboxPolicy,
    effective_document,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.merge import merge_policies


def layers_etag(layers: Sequence[SandboxPolicy]) -> str:
    """The policy etag of the effective policy formed by ``layers``, most general first."""
    return policy_etag(effective_document(merge_policies(list(layers))))


def etag_from_stored(documents: Sequence[Any]) -> str | None:
    """The effective etag of stored policy documents, or None when any one will not parse.

    A document may arrive as a JSON string (a text column) or already decoded. A layer that
    fails to parse makes the whole result None; it is never skipped, since skipping would
    quietly change the effective policy.
    """
    try:
        layers = [
            parse_policy(json.loads(doc) if isinstance(doc, str) else doc) for doc in documents
        ]
    except (PolicyError, ValueError):
        return None
    return layers_etag(layers)


def policy_current(applied: str | None, effective: str | None, *, revoked: bool) -> bool | None:
    """Whether a machine's applied etag matches the effective one.

    None when the machine never reported an etag, is revoked, or the effective policy could not
    be computed. Otherwise True when the two are equal and False when they differ.
    """
    if revoked or applied is None or effective is None:
        return None
    return applied == effective
