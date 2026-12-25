"""Machine policy sync: ``GET /api/v1/ai-sandbox/agent/sync``.

The body is the merged policy for the machine's organisation and team, the poll values, and the
sandboxes an operator has asked this machine to stop. The ETag is a digest of the policy etag
and the stop list together, so a pending stop always changes it and defeats a 304.

Layers are read on every request, never cached, so a policy edit shows on the next poll. A
stored layer that no longer parses is a 500 ``stored_policy_invalid``, never a silent skip.
"""

import asyncio
import hashlib
from datetime import datetime
from typing import Any

from quart import Response, g, jsonify, request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from shared.ai_sandbox import effective_document, merge_policies, policy_etag

from ...extensions import db
from ...models_ai_sandbox import AISandboxInstance
from ._ai_sandbox_common import (
    StoredPolicyError,
    load_keyed_layers,
    machine_db_error,
    model_table,
    require_db,
)
from .ai_sandbox_agent import ai_sandbox_agent_bp, require_machine
from .ai_sandbox_agent_validate import etag_matches

#: How often a machine should poll, in seconds.
POLL_INTERVAL_S = 300

#: Longest a machine may run on a cached policy with no contact, in seconds (7 days).
MAX_STALE_S = 604800


def sync_digest(policy_digest: str, stop_sandbox_ids: list[str]) -> str:
    """The sha256 hex that the ETag quotes. Stop ids are sorted, so their order never matters."""
    material = f"{policy_digest}\n{','.join(sorted(stop_sandbox_ids))}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _build_sync(
    database: Any, organization_id: int, team_id: int | None, machine_id: int
) -> dict[str, Any]:
    """Read the layers and the stop list, then merge and hash. Runs off the event loop."""
    keyed = load_keyed_layers(database, organization_id, team_id)
    document = effective_document(merge_policies([policy for _, policy in keyed]))
    digest = policy_etag(document)
    instances = model_table(AISandboxInstance)
    with database.engine.connect() as conn:
        rows = conn.execute(
            select(instances.c.sandbox_id)
            .where(
                instances.c.machine_id == machine_id,
                instances.c.state == "running",
                instances.c.stop_requested_at.is_not(None),
            )
            .order_by(instances.c.sandbox_id)
        ).all()
    return {
        "policy": document,
        "etag": digest,
        "poll_interval_s": POLL_INTERVAL_S,
        "max_stale_s": MAX_STALE_S,
        "stop_sandbox_ids": [row.sandbox_id for row in rows],
    }


@ai_sandbox_agent_bp.errorhandler(StoredPolicyError)
async def _stored_policy_invalid(_exc: StoredPolicyError) -> tuple:
    """A stored policy layer that no longer parses. Fixed body, nothing from the document."""
    return jsonify({"error": "stored_policy_invalid"}), 500


@ai_sandbox_agent_bp.route("/sync", methods=["GET"])
@require_machine
async def sync() -> Any:
    """Return the machine's merged policy and stop list, or 304 when the ETag still matches."""
    machine = g.machine
    try:
        data = await asyncio.to_thread(
            _build_sync,
            require_db(db),
            machine["organization_id"],
            machine["team_id"],
            machine["id"],
        )
    except SQLAlchemyError as exc:
        return machine_db_error(exc, "sync")
    etag = f'"{sync_digest(data["etag"], data["stop_sandbox_ids"])}"'
    if etag_matches(request.headers.get("If-None-Match"), etag):
        response = Response(b"", status=304)
        response.headers["ETag"] = etag
        return response
    response = jsonify(
        {
            "status": "success",
            "data": data,
            "meta": {"timestamp": datetime.utcnow().isoformat()},
        }
    )
    response.headers["ETag"] = etag
    return response
