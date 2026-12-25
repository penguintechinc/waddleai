"""Tests for the AI sandbox policy document parser and etag."""

from __future__ import annotations

from typing import Any

import pytest

from shared.ai_sandbox.document import (
    PolicyError,
    effective_document,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.merge import merge_policies


def ep(host: str, *bins: str, port: int = 443, private: bool = False) -> dict[str, Any]:
    """Build a raw endpoint dict for a layer."""
    return {"host": host, "port": port, "binaries": list(bins), "allow_private": private}


def merged(*docs: dict[str, object]) -> dict[str, Any]:
    """Merge the given layers and return the effective document."""
    return effective_document(merge_policies([parse_policy({"version": 1, **d}) for d in docs]))


def net(*eps: dict[str, object]) -> dict[str, Any]:
    """Wrap endpoints in a network section."""
    return {"network": {"endpoints": list(eps)}}


def test_parse_full_document_round_trips_through_effective_document() -> None:
    """A full document renders with every section and the gVisor switches."""
    doc = {
        "version": 1,
        "network": {"endpoints": [ep("*.github.com", "/usr/bin/git")]},
        "filesystem": {"read_only": ["/usr"], "read_write": ["/var/cache"], "deny": ["~/.ssh"]},
        "env": {"pass_through": ["TERM"]},
        "credentials": ["anthropic"],
        "mcp_servers": ["safe-fetch"],
        "resources": {"cpus": 4, "mem_mib": 4096, "pids_max": 1024, "nofile": 65536},
    }
    out = effective_document(parse_policy(doc))
    assert out["network"]["endpoints"] == [
        {"host": "*.github.com", "port": 443, "binaries": ["/usr/bin/git"], "allow_private": False}
    ]
    assert out["filesystem"] == {
        "read_only": ["/usr"],
        "read_write": ["/var/cache"],
        "deny": ["~/.ssh"],
        "protect_git_hooks": True,
    }
    assert out["env"] == {"pass_through": ["TERM"]}
    assert out["credentials"] == ["anthropic"]
    assert out["mcp_servers"] == ["safe-fetch"]
    assert out["resources"] == {"cpus": 4, "mem_mib": 4096, "pids_max": 1024, "nofile": 65536}
    assert out["gvisor"] == {
        "enforce_tls_sni": True,
        "enforce_binary_identity": True,
        "guest_landlock": True,
    }
    assert out["filesystem"]["protect_git_hooks"] is True


def test_disjoint_binaries_drop_endpoint_not_widen() -> None:
    """Endpoints with no program in common are dropped, never widened."""
    out = merged(net(ep("a.com", "/usr/bin/git")), net(ep("a.com", "/usr/bin/curl")))
    assert out["network"]["endpoints"] == []


def test_empty_binaries_means_any_so_child_list_wins() -> None:
    """An empty program list means any, so the narrower child list wins."""
    out = merged(net(ep("a.com")), net(ep("a.com", "/usr/bin/git")))
    assert out["network"]["endpoints"][0]["binaries"] == ["/usr/bin/git"]


def test_child_cannot_add_host() -> None:
    """A child layer cannot introduce a host the parent did not allow."""
    assert merged(net(ep("a.com")), net(ep("evil.com")))["network"]["endpoints"] == []


def test_broader_child_is_narrowed_to_parent() -> None:
    """A broader child wildcard is narrowed to the parent's exact host."""
    out = merged(net(ep("api.a.com")), net(ep("*.a.com")))
    assert [e["host"] for e in out["network"]["endpoints"]] == ["api.a.com"]


def test_wildcard_does_not_cover_apex() -> None:
    """A wildcard does not cover the bare apex domain."""
    assert merged(net(ep("*.a.com")), net(ep("a.com")))["network"]["endpoints"] == []


def test_allow_private_needs_both() -> None:
    """allow_private survives only when both layers set it."""
    out = merged(net(ep("a.com", private=False)), net(ep("a.com", private=True)))
    assert out["network"]["endpoints"][0]["allow_private"] is False


def test_no_layers_allows_nothing() -> None:
    """Merging no layers renders an empty, allow-nothing policy."""
    out = merged()
    assert out["network"]["endpoints"] == [] and out["credentials"] == []


def test_unset_inherits_but_empty_list_blocks() -> None:
    """An unset field inherits, while an explicit empty list blocks."""
    assert merged({"credentials": ["x"]}, {})["credentials"] == ["x"]
    assert merged({"credentials": ["x"]}, {"credentials": []})["credentials"] == []


def test_deny_unions_and_resources_take_minimum() -> None:
    """Deny unions across layers and resources take the minimum."""
    out = merged(
        {"filesystem": {"deny": ["/a"]}, "resources": {"cpus": 4}},
        {"filesystem": {"deny": ["/b"]}, "resources": {"cpus": 8}},
    )
    assert out["filesystem"]["deny"] == ["/a", "/b"] and out["resources"]["cpus"] == 4


def test_child_path_must_be_inside_parent() -> None:
    """A child path survives only when it sits inside a parent path."""
    out = merged(
        {"filesystem": {"read_write": ["/work"]}},
        {"filesystem": {"read_write": ["/work/app", "/workshop", "/etc"]}},
    )
    assert out["filesystem"]["read_write"] == ["/work/app"]


@pytest.mark.parametrize(
    "doc,path",
    [
        ({"version": 2}, "version"),
        ({"version": True}, "version"),
        ({"version": 1, "gvisor": {}}, "gvisor"),
        (
            {"version": 1, "network": {"endpoints": [ep("a.com", port=0)]}},
            "network.endpoints[0].port",
        ),
        (
            {"version": 1, "network": {"endpoints": [ep("a.com", port=True)]}},
            "network.endpoints[0].port",
        ),
        ({"version": 1, "network": {"endpoints": [ep("*")]}}, "network.endpoints[0].host"),
        ({"version": 1, "network": {"endpoints": [ep("a.*.com")]}}, "network.endpoints[0].host"),
        ({"version": 1, "filesystem": {"read_only": ["/a/../etc"]}}, "filesystem.read_only[0]"),
        ({"version": 1, "resources": {"cpus": True}}, "resources.cpus"),
        ({"version": 1, "credentials": ["sk-ant-secret value"]}, "credentials[0]"),
    ],
)
def test_invalid_documents_name_the_bad_field(doc: dict[str, object], path: str) -> None:
    """Invalid documents raise PolicyError naming the offending field."""
    with pytest.raises(PolicyError) as err:
        parse_policy(doc)
    assert err.value.path == path


def test_unknown_nested_key_is_an_error() -> None:
    """Unknown keys are rejected at nested levels."""
    bad = {"version": 1, "network": {"endpoints": [{**ep("a.com"), "extra": 1}]}}
    with pytest.raises(PolicyError) as err:
        parse_policy(bad)
    assert err.value.path == "network.endpoints[0].extra"


def test_oversized_document_is_rejected_with_empty_path() -> None:
    """Documents over 256 KiB are rejected with an empty path."""
    big = {"version": 1, "credentials": [f"c{i}" for i in range(60000)]}
    with pytest.raises(PolicyError) as err:
        parse_policy(big)
    assert err.value.path == ""


def test_paths_are_normalised_and_containment_is_by_segment() -> None:
    """Paths normalise trailing slashes and containment is by whole segments."""
    out = merged(
        {"filesystem": {"read_only": ["/usr/"]}}, {"filesystem": {"read_only": ["/usr/bin"]}}
    )
    assert out["filesystem"]["read_only"] == ["/usr/bin"]
    out = merged({"filesystem": {"read_only": ["/"]}}, {"filesystem": {"read_only": ["/usr"]}})
    assert out["filesystem"]["read_only"] == ["/usr"]
    out = merged({"filesystem": {"read_only": ["~/x"]}}, {"filesystem": {"read_only": ["/x"]}})
    assert out["filesystem"]["read_only"] == []


def test_policy_etag_ignores_key_order() -> None:
    """The etag ignores key order but changes with content."""
    a = {"b": 1, "a": [2, 1]}
    b = {"a": [2, 1], "b": 1}
    assert policy_etag(a) == policy_etag(b)
    assert policy_etag(a) != policy_etag({"a": [1, 2], "b": 1})


def test_merge_is_associative() -> None:
    """Merging three layers flat equals merging them pairwise."""
    docs: list[dict[str, Any]] = [
        {"credentials": ["x", "y"], "resources": {"cpus": 4}},
        {"network": {"endpoints": [ep("*.a.com"), ep("b.com", "/usr/bin/git")]}},
        {"network": {"endpoints": [ep("api.a.com", private=True)]}, "credentials": ["x"]},
    ]
    layers = [parse_policy({"version": 1, **d}) for d in docs]
    flat = merge_policies(layers)
    nested = merge_policies([merge_policies(layers[:2]), layers[2]])
    assert flat == nested


def _doc(**sections: object) -> dict[str, Any]:
    """Build a version-1 document with the given sections."""
    return {"version": 1, **sections}


@pytest.mark.parametrize(
    "doc,path",
    [
        (_doc(credentials=["x\n"]), "credentials[0]"),
        (_doc(mcp_servers=["safe-fetch\n"]), "mcp_servers[0]"),
        (_doc(env={"pass_through": ["PATH\n"]}), "env.pass_through[0]"),
        (_doc(network={"endpoints": [ep("a.com\n")]}), "network.endpoints[0].host"),
        (_doc(network={"endpoints": [ep("a.com\nevil.com")]}), "network.endpoints[0].host"),
    ],
)
def test_trailing_newline_is_rejected(doc: dict[str, object], path: str) -> None:
    """Regex validation uses fullmatch, so a trailing newline never passes."""
    with pytest.raises(PolicyError) as err:
        parse_policy(doc)
    assert err.value.path == path


def test_non_ascii_host_is_rejected_before_lowercasing() -> None:
    """Hosts must be ASCII, so Unicode case folding cannot change their meaning."""
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(network={"endpoints": [ep("\u0130.com")]}))
    assert err.value.path == "network.endpoints[0].host"


def test_wildcard_over_numeric_labels_is_rejected() -> None:
    """A wildcard whose domain is all numeric, such as *.0.1, is an IP-like pattern."""
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(network={"endpoints": [ep("*.0.1")]}))
    assert err.value.path == "network.endpoints[0].host"


def test_host_longer_than_253_characters_is_rejected() -> None:
    """DNS names are capped at 253 characters."""
    long_host = ".".join(["a" * 60] * 5) + ".com"
    assert len(long_host) > 253
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(network={"endpoints": [ep(long_host)]}))
    assert err.value.path == "network.endpoints[0].host"


@pytest.mark.parametrize("version", [1.0, True, "1"])
def test_version_must_be_the_integer_one(version: object) -> None:
    """Only the integer 1 is accepted, not 1.0, True, or a string."""
    with pytest.raises(PolicyError) as err:
        parse_policy({"version": version})
    assert err.value.path == "version"


@pytest.mark.parametrize("path", ["//", "/work//app", "/work/app//", "~//x"])
def test_double_slash_is_rejected_not_normalised(path: str) -> None:
    """A path containing // is rejected rather than silently collapsed."""
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(filesystem={"read_only": [path]}))
    assert err.value.path == "filesystem.read_only[0]"


def test_more_than_500_endpoints_is_rejected() -> None:
    """A document may hold at most 500 endpoints."""
    eps = [ep(f"h{i}.example.com") for i in range(501)]
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(network={"endpoints": eps}))
    assert err.value.path == "network.endpoints"


def test_exactly_500_endpoints_is_accepted() -> None:
    """The 500-endpoint limit is inclusive."""
    eps = [ep(f"h{i}.example.com") for i in range(500)]
    assert len(parse_policy(_doc(network={"endpoints": eps})).endpoints or ()) == 500


@pytest.mark.parametrize(
    "resource,value",
    [("cpus", 1025), ("mem_mib", 16777217), ("pids_max", 4194305), ("nofile", 1048577)],
)
def test_resource_maxima_are_enforced(resource: str, value: int) -> None:
    """Each resource has an upper bound; one above it is rejected."""
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(resources={resource: value}))
    assert err.value.path == f"resources.{resource}"


@pytest.mark.parametrize(
    "resource,value",
    [("cpus", 1024), ("mem_mib", 16777216), ("pids_max", 4194304), ("nofile", 1048576)],
)
def test_resource_maxima_are_inclusive(resource: str, value: int) -> None:
    """Each maximum is itself accepted."""
    assert getattr(parse_policy(_doc(resources={resource: value})), resource) == value


def test_deeply_nested_input_raises_policy_error() -> None:
    """Pathological nesting must not escape as RecursionError."""
    nested: list[object] = []
    for _ in range(100_000):
        nested = [nested]
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(credentials=nested))
    assert err.value.path == ""


def test_lone_surrogate_raises_policy_error_from_parse() -> None:
    """A string that cannot be UTF-8 encoded is rejected by parse_policy itself."""
    with pytest.raises(PolicyError):
        parse_policy(_doc(filesystem={"read_only": ["/\ud800"]}))


def test_more_than_200_programs_per_endpoint_is_rejected() -> None:
    """An endpoint may name at most 200 programs."""
    bins = [f"/usr/bin/p{i}" for i in range(201)]
    with pytest.raises(PolicyError) as err:
        parse_policy(_doc(network={"endpoints": [ep("example.com", *bins)]}))
    assert err.value.path == "network.endpoints[0].binaries"


def test_exactly_200_programs_per_endpoint_is_accepted() -> None:
    """The 200-program limit is inclusive."""
    bins = [f"/usr/bin/p{i}" for i in range(200)]
    endpoint = parse_policy(_doc(network={"endpoints": [ep("example.com", *bins)]})).endpoints
    assert endpoint is not None and len(endpoint[0].binaries) == 200


def test_candidate_hosts_are_computed_once_per_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Covering hosts are derived once per host, not once per program."""
    from shared.ai_sandbox import document

    calls: list[str] = []
    real = document._candidate_hosts

    def counting(host: str) -> list[str]:
        """Record the host and delegate to the real function."""
        calls.append(host)
        return real(host)

    monkeypatch.setattr(document, "_candidate_hosts", counting)
    bins = [f"/usr/bin/p{i}" for i in range(50)]
    parse_policy(_doc(network={"endpoints": [ep("api.example.com", *bins)]}))
    assert calls == ["api.example.com"]
