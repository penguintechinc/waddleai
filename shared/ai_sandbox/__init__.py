"""WaddleAI-managed gVisor sandbox policies for coding agents.

Stage 1 covers the policy document and the tighten-only merge. The package has no
dependency on hook code.
"""

from shared.ai_sandbox.applied import (
    effective_and_etag,
    etag_from_stored,
    layers_etag,
    policy_current,
)
from shared.ai_sandbox.conflicts import is_expected_conflict
from shared.ai_sandbox.document import (
    Endpoint,
    PolicyError,
    SandboxPolicy,
    effective_document,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.layers import unset_fields
from shared.ai_sandbox.limits import MAX_ERROR_FIELD_CHARS
from shared.ai_sandbox.merge import merge_policies

__all__ = [
    "MAX_ERROR_FIELD_CHARS",
    "Endpoint",
    "effective_and_etag",
    "PolicyError",
    "SandboxPolicy",
    "effective_document",
    "etag_from_stored",
    "layers_etag",
    "policy_current",
    "is_expected_conflict",
    "merge_policies",
    "parse_policy",
    "unset_fields",
    "policy_etag",
]
