"""Tests for tighten-only merging of sandbox policies."""

from __future__ import annotations

import random

from shared.ai_sandbox.document import Endpoint, SandboxPolicy, parse_policy
from shared.ai_sandbox.merge import merge_policies

Probe = tuple[str, int, str, bool]


def test_randomised_merge_never_widens_any_layer() -> None:
    """A seeded random merge never allows a probe that any restricting layer forbids."""
    hosts = ["a.com", "*.a.com", "api.a.com", "*.x.a.com", "evil.com", "*.b.com"]
    ports = [443, 80]
    bins = [[], ["/usr/bin/git"], ["/usr/bin/curl"], ["/usr/bin/git", "/usr/bin/curl"]]
    probe_hosts = ["a.com", "api.a.com", "x.a.com", "x.x.a.com", "x.b.com", "evil.com", "b.com"]
    probe_progs = ["/usr/bin/git", "/usr/bin/curl", "/usr/bin/wget"]

    def matches(entry: Endpoint, host: str, port: int, prog: str, private: bool) -> bool:
        if entry.port != port:
            return False
        if entry.host.startswith("*."):
            if not host.endswith(entry.host[1:]):
                return False
        elif entry.host != host:
            return False
        if entry.binaries and prog not in entry.binaries:
            return False
        return entry.allow_private or not private

    def allows(endpoints: tuple[Endpoint, ...], probe: Probe) -> bool:
        return any(matches(e, *probe) for e in endpoints)

    rng = random.Random(20261224)  # noqa: S311 - seeded test data, not crypto
    for _ in range(300):
        layers: list[SandboxPolicy] = []
        for _layer in range(rng.randint(2, 3)):
            eps = [
                {
                    "host": rng.choice(hosts),
                    "port": rng.choice(ports),
                    "binaries": rng.choice(bins),
                    "allow_private": rng.random() < 0.5,
                }
                for _ in range(rng.randint(0, 3))
            ]
            layers.append(parse_policy({"version": 1, "network": {"endpoints": eps}}))
        merged = merge_policies(layers)
        if merged.endpoints is None:
            continue
        for host in probe_hosts:
            for port in ports:
                for prog in probe_progs:
                    for private in (False, True):
                        probe = (host, port, prog, private)
                        if not allows(merged.endpoints, probe):
                            continue
                        for layer in layers:
                            if layer.endpoints is not None:
                                assert allows(layer.endpoints, probe), (probe, layers)
