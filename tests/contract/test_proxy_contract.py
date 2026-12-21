"""Golden-snapshot contract tests for the proxy service's `/v1/*` and `/mem0/*` HTTP surface.

Captured against the current implementation. These snapshots are the
behavior baseline that upcoming k8s/dependency changes must preserve.

Do not modify `conftest.py` or `snapshot.py` -- see tests/contract/ for the
shared harness (`proxy_url` fixture, `assert_snapshot`).

Auth: the `proxy_url` fixture boots the proxy with WADDLEAI_STUB_UPSTREAM=1,
which seeds one deterministic org/user/api_key and mints a real signed
Bearer JWT (see ProxyServer._seed_contract_test_data() in
proxy/apps/proxy_server/main.py). `_auth()` fetches that token (and the
seeded wa- API key) from the test-only `/_contract_test/token` endpoint,
which only exists under that flag. Some responses still genuinely capture
current bugs (e.g. the mem0 delete/clear routes 500ing with an HTML body
against the sqlite contract-test schema) -- that is intentional: the point of
a golden snapshot is to lock in *current* behavior, not idealized behavior.
(The /v1/chat/completions and /v1/messages malformed-body snapshots were
updated from 500 to 400 by audit-2026-09-14-wave2 once input validation was
added -- see those two tests.)
"""

import httpx

from tests.contract.snapshot import assert_snapshot


def _auth(base):
    """Fetch the seeded Bearer JWT + wa- API key from the test-only endpoint."""
    r = httpx.get(f"{base}/_contract_test/token")
    body = r.json()
    return body["token"], body["api_key"]


def _bearer_headers(base):
    token, _ = _auth(base)
    return {"Authorization": f"Bearer {token}"}


def _member_headers(base):
    """Second seeded same-org user, role 'user' — no memory:moderate."""
    r = httpx.get(f"{base}/_contract_test/token")
    return {"Authorization": f"Bearer {r.json()['member_token']}"}


def _drop_keys(obj, *keys):
    """Recursively strip keys that snapshot.py's normalizer does not catch.

    `created` (chat.completion / int(time.time()) epoch) is not in
    snapshot.py's `_VOLATILE_KEYS` (only `created_at` is), so it is excluded
    here instead of editing the shared normalizer -- mirrors the pattern in
    test_management_contract.py.
    """
    if isinstance(obj, dict):
        return {k: _drop_keys(v, *keys) for k, v in obj.items() if k not in keys}
    if isinstance(obj, list):
        return [_drop_keys(v, *keys) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------


def test_models_list(proxy_url):
    """GET /v1/models with a valid Bearer JWT returns the seeded model list."""
    r = httpx.get(f"{proxy_url}/v1/models", headers=_bearer_headers(proxy_url))
    assert_snapshot("proxy_models_list", status=r.status_code, body=r.json())


def test_models_unauth(proxy_url):
    """GET /v1/models with no Authorization header is rejected."""
    r = httpx.get(f"{proxy_url}/v1/models")
    assert_snapshot("proxy_models_unauth", status=r.status_code, body=r.json())


# ---------------------------------------------------------------------------
# /v1/chat/completions
# ---------------------------------------------------------------------------


def test_chat_completions(proxy_url):
    """POST /v1/chat/completions with valid auth and body returns 200 + completion."""
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers=_bearer_headers(proxy_url),
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "hello world"}]},
    )
    assert_snapshot(
        "proxy_chat_completions", status=r.status_code, body=_drop_keys(r.json(), "created")
    )


def test_chat_completions_unauth(proxy_url):
    """POST /v1/chat/completions with no Authorization header is rejected."""
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert_snapshot("proxy_chat_completions_unauth", status=r.status_code, body=r.json())


def test_chat_completions_malformed_body(proxy_url):
    """POST /v1/chat/completions with a non-JSON body returns a 400, not a 500.

    # regression: audit-2026-09-14-wave2 -- input validation now parses the body
    # with silent=True and rejects a non-JSON/non-object payload with a 400 in
    # the OpenAI error envelope, before any pipeline work. Previously the
    # BadRequest was caught by the outer `except` and surfaced as a generic 500
    # (a documented bug this snapshot used to pin).
    """
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers={**_bearer_headers(proxy_url), "Content-Type": "application/json"},
        content=b"not-json",
    )
    assert_snapshot("proxy_chat_completions_malformed", status=r.status_code, body=r.json())


# ---------------------------------------------------------------------------
# /v1/messages (Anthropic-compatible)
#
# claude_messages() now uses unified get_current_user() authentication.
# The OIDCAuthMiddleware's api_key_verifier handles x-api-key and wa- keys
# uniformly (alongside Bearer JWT). Single header required (Bearer JWT,
# x-api-key, or raw wa- key).
# ---------------------------------------------------------------------------


def _messages_auth_headers(base):
    token, api_key = _auth(base)
    return {"Authorization": f"Bearer {token}", "x-api-key": api_key}


def test_messages(proxy_url):
    """POST /v1/messages with a valid Bearer JWT + x-api-key returns 200.

    # regression: gh-130 -- API-key auth (shared/auth/rbac.py) 500'd/401'd
    # on the update_record() penguin_dal incompatibility.
    """
    r = httpx.post(
        f"{proxy_url}/v1/messages",
        headers=_messages_auth_headers(proxy_url),
        json={
            "model": "claude-3-sonnet-20240229",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert_snapshot("proxy_messages", status=r.status_code, body=r.json())


def test_messages_unauth(proxy_url):
    """POST /v1/messages with no Authorization header at all is rejected.

    Rejected by OIDCAuthMiddleware before claude_messages()'s own
    x-api-key check ever runs.
    """
    r = httpx.post(
        f"{proxy_url}/v1/messages",
        json={
            "model": "claude-3-sonnet-20240229",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert_snapshot("proxy_messages_unauth", status=r.status_code, body=r.json())


def test_messages_malformed_body(proxy_url):
    """POST /v1/messages with a non-JSON body returns a 400, not a 500.

    # regression: audit-2026-09-14-wave2 -- same fix as chat_completions:
    # validation rejects a non-JSON/non-object body with a 400 in the Anthropic
    # error envelope before the pipeline runs (previously a generic 500).
    """
    r = httpx.post(
        f"{proxy_url}/v1/messages",
        headers={**_messages_auth_headers(proxy_url), "Content-Type": "application/json"},
        content=b"not-json",
    )
    assert_snapshot("proxy_messages_malformed", status=r.status_code, body=r.json())


# ---------------------------------------------------------------------------
def test_chat_completions_auth_bearer_jwt(proxy_url):
    """Bearer JWT auth (regression) — existing path unchanged.

    # regression: gh-130
    """
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers=_bearer_headers(proxy_url),
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "test"}]},
    )
    assert r.status_code == 200, f"Bearer JWT auth failed: {r.json()}"


def test_chat_completions_auth_xapikey_alone(proxy_url):
    """x-api-key header alone (no Authorization) — new via middleware.

    # regression: gh-130 -- authenticate_api_key()'s update_record() call
    # (shared/auth/rbac.py) raised AttributeError on every otherwise-valid
    # wa- key, surfaced upstream as a generic 401.
    """
    _, api_key = _auth(proxy_url)
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers={"x-api-key": api_key},
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "test"}]},
    )
    assert r.status_code == 200, f"x-api-key auth failed: {r.json()}"


def test_chat_completions_auth_raw_wa_key(proxy_url):
    """Authorization: <wa-key> (raw, no Bearer prefix) — new via middleware.

    # regression: gh-130
    """
    _, api_key = _auth(proxy_url)
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers={"Authorization": api_key},
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "test"}]},
    )
    assert r.status_code == 200, f"raw wa- key auth failed: {r.json()}"


def test_chat_completions_auth_bearer_wa_key(proxy_url):
    """Authorization: Bearer <wa-key> (key in bearer slot) — new via middleware.

    # regression: gh-130
    """
    _, api_key = _auth(proxy_url)
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "test"}]},
    )
    assert r.status_code == 200, f"Bearer wa- key auth failed: {r.json()}"


def test_chat_completions_auth_bad_key(proxy_url):
    """Bad/garbage key → 401."""
    r = httpx.post(
        f"{proxy_url}/v1/chat/completions",
        headers={"x-api-key": "wa-invalid-key-badvalue"},
        json={"model": "gpt-3.5-turbo", "messages": [{"role": "user", "content": "test"}]},
    )
    assert r.status_code == 401, f"Bad key should fail: got {r.status_code}"


def test_messages_auth_xapikey_alone(proxy_url):
    """Claude Messages: x-api-key alone (no Bearer JWT) — was broken, now fixed.

    # regression: gh-130
    """
    _, api_key = _auth(proxy_url)
    r = httpx.post(
        f"{proxy_url}/v1/messages",
        headers={"x-api-key": api_key},
        json={
            "model": "claude-3-sonnet-20240229",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert r.status_code == 200, f"Messages x-api-key auth failed: {r.json()}"


def test_messages_auth_bad_key(proxy_url):
    """Claude Messages: bad key → 401."""
    r = httpx.post(
        f"{proxy_url}/v1/messages",
        headers={"x-api-key": "wa-invalid-bad-secret"},
        json={
            "model": "claude-3-sonnet-20240229",
            "max_tokens": 100,
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert r.status_code == 401, f"Bad key should fail: got {r.status_code}"


# ---------------------------------------------------------------------------
# Memory access-control scope (personal vs org) — see
# docs/superpowers/specs/2026-07-14-memory-access-control-design.md
# ---------------------------------------------------------------------------


