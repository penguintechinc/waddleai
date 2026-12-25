"""Tests for tighten-only merging of sandbox policies.

gshell evaluates endpoints in order and takes allow_private from the first entry that
matches (host, port, program). The randomized test checks gshell's first-match over the
merged output against a matcher that reads the raw layer dicts directly. A triple is
allowed if every layer that sets endpoints has a matching entry, and may reach private
addresses only if every matching entry in every such layer allows private.
"""

from __future__ import annotations

import random
from itertools import product
from typing import Any

from shared.ai_sandbox.document import (
    SandboxPolicy,
    effective_document,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.merge import merge_policies

Probe = tuple[str, int, str]
Entry = dict[str, Any]
RawEndpoint = dict[str, Any]

_HOSTS = [
    "a.com",
    "*.a.com",
    "api.a.com",
    "x.a.com",
    "*.x.a.com",
    "y.x.a.com",
    "*.b.com",
    "evil.com",
]
_PORTS = [443, 80]
_BINARIES: list[list[str]] = [
    [],
    ["/usr/bin/git"],
    ["/usr/bin/curl"],
    ["/usr/bin/git", "/usr/bin/curl"],
]
_PROBE_HOSTS = ["a.com", "api.a.com", "x.a.com", "x.x.a.com", "y.x.a.com", "x.b.com", "b.com"]
_PROBE_PROGS = ["/usr/bin/git", "/usr/bin/curl", "/usr/bin/wget"]


def _host_matches(pattern: str, host: str) -> bool:
    """Match one host pattern against a concrete host."""
    if pattern.startswith("*."):
        return host.endswith(pattern[1:])
    return host == pattern


def _entry_matches(entry: Entry, probe: Probe) -> bool:
    """Return True if an effective entry matches a probe on host, port, and program."""
    host, port, prog = probe
    if entry["port"] != port or not _host_matches(entry["host"], host):
        return False
    return not entry["binaries"] or prog in entry["binaries"]


def _raw_matches(entry: RawEndpoint, probe: Probe) -> bool:
    """Return True if a raw input endpoint matches a probe. Reads the input, not the code."""
    host, port, prog = probe
    if entry["port"] != port or not _host_matches(entry["host"], host):
        return False
    return not entry["binaries"] or prog in entry["binaries"]


def _gshell_first_match(entries: list[Entry], probe: Probe) -> tuple[bool, bool]:
    """Return (allowed, private) as gshell does: the first matching entry decides."""
    for entry in entries:
        if _entry_matches(entry, probe):
            return True, bool(entry["allow_private"])
    return False, False


def _expected(layers: list[list[RawEndpoint]], probe: Probe) -> tuple[bool, bool]:
    """Return (allowed, private) from the raw layers under the most-restrictive rule."""
    per_layer = [[e for e in layer if _raw_matches(e, probe)] for layer in layers]
    allowed = all(per_layer)
    private = allowed and all(e["allow_private"] for matches in per_layer for e in matches)
    return allowed, private


def _random_endpoints(rng: random.Random) -> list[RawEndpoint]:
    """Generate a random layer's endpoint list with overlaps, wildcards, and mixed flags."""
    return [
        {
            "host": rng.choice(_HOSTS),
            "port": rng.choice(_PORTS),
            "binaries": list(rng.choice(_BINARIES)),
            "allow_private": rng.random() < 0.5,
        }
        for _ in range(rng.randint(0, 4))
    ]


def _random_raw(rng: random.Random) -> list[list[RawEndpoint]]:
    """Generate two or three raw layers, each setting endpoints."""
    return [_random_endpoints(rng) for _ in range(rng.randint(2, 3))]


def _policies(raw: list[list[RawEndpoint]]) -> list[SandboxPolicy]:
    """Parse raw layers into policies."""
    return [parse_policy({"version": 1, "network": {"endpoints": eps}}) for eps in raw]


def _random_layers(rng: random.Random) -> list[SandboxPolicy]:
    """Generate two or three random policy layers, each setting endpoints."""
    return _policies(_random_raw(rng))


def test_randomised_merge_matches_raw_most_restrictive_semantics() -> None:
    """Merged gshell behaviour equals the intended semantics computed from the raw layers."""
    rng = random.Random(20261224)  # noqa: S311 - seeded test data, not cryptographic
    for _ in range(300):
        raw = _random_raw(rng)
        merged_entries: list[Entry] = effective_document(merge_policies(_policies(raw)))["network"][
            "endpoints"
        ]
        for host, port, prog in product(_PROBE_HOSTS, _PORTS, _PROBE_PROGS):
            probe = (host, port, prog)
            got = _gshell_first_match(merged_entries, probe)
            assert got == _expected(raw, probe), (probe, raw, merged_entries)


def test_randomised_self_merge_is_idempotent() -> None:
    """Merging a policy with itself gives the same effective document and etag."""
    rng = random.Random(7)  # noqa: S311 - seeded test data
    for _ in range(200):
        layer = _random_layers(rng)[0]
        once = effective_document(merge_policies([layer]))
        twice = effective_document(merge_policies([layer, layer]))
        assert once == twice
        assert policy_etag(once) == policy_etag(twice)
        assert effective_document(layer) == once


def test_randomised_merge_is_associative() -> None:
    """Flat, left-nested and right-nested merges give identical documents and etags."""
    rng = random.Random(11)  # noqa: S311 - seeded test data
    for _ in range(200):
        a, b, c = (_random_layers(rng)[0] for _ in range(3))
        flat = effective_document(merge_policies([a, b, c]))
        left = effective_document(merge_policies([merge_policies([a, b]), c]))
        right = effective_document(merge_policies([a, merge_policies([b, c])]))
        assert left == flat == right
        assert policy_etag(left) == policy_etag(flat) == policy_etag(right)


def _endpoints(doc: dict[str, Any]) -> list[Entry]:
    """Return the effective endpoint list of a single-layer document."""
    return effective_document(parse_policy({"version": 1, **doc}))["network"]["endpoints"]


def _ep(host: str, *bins: str, port: int = 443, private: bool = False) -> dict[str, Any]:
    """Build a raw endpoint dict."""
    return {"host": host, "port": port, "binaries": list(bins), "allow_private": private}


def test_overlapping_wildcards_do_not_gain_a_joint_entry() -> None:
    """Two wildcards that jointly cover a host do not create a new entry for it.

    Merging the layer with itself must give the same document as the layer alone. The
    old program-union grouping added y.x.a.com [/curl, /git] private=false, which no single
    entry covers.
    """
    layer = parse_policy(
        {
            "version": 1,
            "network": {
                "endpoints": [
                    _ep("*.a.com", "/usr/bin/git"),
                    _ep("*.x.a.com", "/usr/bin/curl"),
                    _ep("y.x.a.com", private=True),
                ]
            },
        }
    )
    once = effective_document(merge_policies([layer]))
    twice = effective_document(merge_policies([layer, layer]))
    assert once == twice
    assert policy_etag(once) == policy_etag(twice)
    assert len(once["network"]["endpoints"]) == 3
    entries = once["network"]["endpoints"]
    assert _gshell_first_match(entries, ("y.x.a.com", 443, "/usr/bin/git")) == (True, False)


def test_single_layer_restricted_overlap_is_listed_first() -> None:
    """Within one layer, a false entry sorts before an overlapping true wildcard."""
    eps = [_ep("*.a.com", private=True), _ep("api.a.com", private=False)]
    entries = _endpoints({"network": {"endpoints": eps}})
    assert entries[0]["host"] == "api.a.com" and entries[0]["allow_private"] is False
    assert _gshell_first_match(entries, ("api.a.com", 443, "/usr/bin/git")) == (True, False)
    assert _gshell_first_match(entries, ("x.a.com", 443, "/usr/bin/git")) == (True, True)


def test_single_layer_any_program_does_not_widen_restricted_program() -> None:
    """A private any-program entry cannot make a restricted private-false entry private."""
    eps = [_ep("a.com", "/usr/bin/git", private=True), _ep("a.com", private=False)]
    entries = _endpoints({"network": {"endpoints": eps}})
    assert _gshell_first_match(entries, ("a.com", 443, "/usr/bin/git")) == (True, False)


def test_merged_restricted_overlap_is_listed_first() -> None:
    """A merge keeps the restricted entry ahead of the broader private wildcard."""
    first = {"network": {"endpoints": [_ep("*.a.com", private=True)]}}
    second = {
        "network": {"endpoints": [_ep("*.a.com", private=True), _ep("api.a.com", private=False)]}
    }
    layers = [parse_policy({"version": 1, **d}) for d in (first, second)]
    entries = effective_document(merge_policies(layers))["network"]["endpoints"]
    assert _gshell_first_match(entries, ("api.a.com", 443, "/usr/bin/git")) == (True, False)
    assert _gshell_first_match(entries, ("x.a.com", 443, "/usr/bin/git")) == (True, True)


def test_unset_field_lets_a_lower_scope_set_it() -> None:
    """An unset field sets no limit, so a lower scope may set it."""
    lower = parse_policy({"version": 1, "network": {"endpoints": [_ep("a.com")]}})
    assert merge_policies([SandboxPolicy(), lower]) == lower


def test_subsumed_same_flag_entries_are_removed() -> None:
    """An entry covered by another entry with the same allow_private is dropped."""
    eps = [
        _ep("*.a.com", "/usr/bin/git"),
        _ep("api.a.com", "/usr/bin/git"),
        _ep("*.a.com"),
    ]
    entries = _endpoints({"network": {"endpoints": eps}})
    assert entries == [{"host": "*.a.com", "port": 443, "binaries": [], "allow_private": False}]


def test_different_flag_entries_are_never_removed() -> None:
    """A private entry is not dropped because a false entry covers it, or vice versa."""
    eps = [_ep("*.a.com", private=True), _ep("api.a.com", private=False)]
    assert len(_endpoints({"network": {"endpoints": eps}})) == 2


def test_same_host_port_flag_entries_union_their_programs() -> None:
    """Entries with the same host, port and flag union their program lists exactly."""
    eps = [_ep("a.com", "/usr/bin/git"), _ep("a.com", "/usr/bin/curl")]
    entries = _endpoints({"network": {"endpoints": eps}})
    assert entries == [
        {
            "host": "a.com",
            "port": 443,
            "binaries": ["/usr/bin/curl", "/usr/bin/git"],
            "allow_private": False,
        }
    ]


def test_any_program_absorbs_a_restricted_list_in_the_same_group() -> None:
    """An any-program entry absorbs restricted entries with the same host, port and flag."""
    eps = [_ep("a.com", "/usr/bin/git"), _ep("a.com")]
    assert _endpoints({"network": {"endpoints": eps}}) == [
        {"host": "a.com", "port": 443, "binaries": [], "allow_private": False}
    ]


def test_adversarial_merge_stays_bounded_and_fast() -> None:
    """A 200 x 200 exact-host times wildcard merge stays within the input size.

    Without grouping, the pairwise product yields about 40k distinct entries and the
    quadratic subsumption pass never finishes.
    """
    left = parse_policy(
        {
            "version": 1,
            "network": {
                "endpoints": [
                    {"host": f"h{i}.a.com", "port": 443, "binaries": []} for i in range(200)
                ]
            },
        }
    )
    right = parse_policy(
        {
            "version": 1,
            "network": {
                "endpoints": [
                    {"host": "*.a.com", "port": 443, "binaries": [f"/usr/bin/p{j}"]}
                    for j in range(200)
                ]
            },
        }
    )
    merged = merge_policies([left, right])
    assert merged.endpoints is not None and len(merged.endpoints) <= 400
