"""Tighten-only merge of sandbox policy layers.

Each layer is a set of allowed things. Merging intersects the sets, so a lower scope
can only remove permissions that a higher scope granted. A field set by no layer stays
``None`` (unrestricted in the merge) and is rendered as empty only by
:func:`shared.ai_sandbox.document.effective_document`. Because every operation is a set
intersection over canonical representations, merging is associative.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from shared.ai_sandbox.document import Endpoint, SandboxPolicy, canonical_endpoints


def _segments(path: str) -> tuple[str, tuple[str, ...]]:
    """Split a normalised path into a base (``"/"`` or ``"~"``) and its segments."""
    if path.startswith("~/"):
        rest = path[2:]
        base = "~"
    else:
        rest = path[1:]
        base = "/"
    return base, tuple(rest.split("/")) if rest else ()


def path_contains(parent: str, child: str) -> bool:
    """Return True if ``parent`` covers ``child`` by whole path segments.

    ``/work`` contains ``/work/app`` but not ``/workshop``. ``/`` contains every absolute
    path. ``~/x`` and absolute paths never contain each other.
    """
    parent_base, parent_segs = _segments(parent)
    child_base, child_segs = _segments(child)
    return parent_base == child_base and child_segs[: len(parent_segs)] == parent_segs


def _intersect_paths(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    """Intersect two path lists, keeping the deeper path of each containing pair."""
    kept: set[str] = set()
    for a in left:
        for b in right:
            if path_contains(a, b):
                kept.add(b)
            elif path_contains(b, a):
                kept.add(a)
    return tuple(sorted(kept))


def _host_subset(inner: str, outer: str) -> bool:
    """Return True if every host matched by ``inner`` is matched by ``outer``.

    Hosts are exact names or ``*.domain`` wildcards that match any name ending in
    ``.domain``. ``*.x.com`` does not match ``x.com``.
    """
    if not outer.startswith("*."):
        return inner == outer
    outer_domain = outer[2:]
    if inner.startswith("*."):
        inner_domain = inner[2:]
        return inner_domain == outer_domain or inner_domain.endswith("." + outer_domain)
    return inner.endswith("." + outer_domain)


def _intersect_hosts(a: str, b: str) -> str | None:
    """Return the narrower of two host patterns, or None if they share no host.

    Two suffix patterns are either nested or disjoint, so the narrower pattern is exact.
    """
    if _host_subset(a, b):
        return a
    if _host_subset(b, a):
        return b
    return None


def _intersect_endpoints(a: Endpoint, b: Endpoint) -> Endpoint | None:
    """Intersect two endpoint entries. An empty binaries list means any program."""
    host = _intersect_hosts(a.host, b.host)
    if host is None or a.port != b.port:
        return None
    if not a.binaries:
        binaries = b.binaries
    elif not b.binaries:
        binaries = a.binaries
    else:
        common = tuple(sorted(set(a.binaries) & set(b.binaries)))
        if not common:
            return None
        binaries = common
    return Endpoint(
        host=host,
        port=a.port,
        binaries=binaries,
        allow_private=a.allow_private and b.allow_private,
    )


def _intersect_endpoint_lists(
    left: tuple[Endpoint, ...], right: tuple[Endpoint, ...]
) -> tuple[Endpoint, ...]:
    """Intersect two endpoint unions as the pairwise intersection of their entries."""
    pairs = (_intersect_endpoints(a, b) for a in left for b in right)
    return canonical_endpoints([e for e in pairs if e is not None])


def _intersect_names(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    """Intersect two plain name lists."""
    return tuple(sorted(set(left) & set(right)))


def _lift[T](left: T | None, right: T | None, combine: Callable[[T, T], T]) -> T | None:
    """Combine two optional values. ``None`` means unset and is the identity."""
    if left is None:
        return right
    if right is None:
        return left
    return combine(left, right)


def _min_opt(left: int | None, right: int | None) -> int | None:
    """Take the tighter of two optional resource limits."""
    return _lift(left, right, min)


def _combine(a: SandboxPolicy, b: SandboxPolicy) -> SandboxPolicy:
    """Tighten ``a`` by ``b``. Lists intersect, ``deny`` unions, resources take the minimum."""
    return SandboxPolicy(
        endpoints=_lift(a.endpoints, b.endpoints, _intersect_endpoint_lists),
        read_only=_lift(a.read_only, b.read_only, _intersect_paths),
        read_write=_lift(a.read_write, b.read_write, _intersect_paths),
        deny=tuple(sorted(set(a.deny) | set(b.deny))),
        env_pass_through=_lift(a.env_pass_through, b.env_pass_through, _intersect_names),
        credentials=_lift(a.credentials, b.credentials, _intersect_names),
        mcp_servers=_lift(a.mcp_servers, b.mcp_servers, _intersect_names),
        cpus=_min_opt(a.cpus, b.cpus),
        mem_mib=_min_opt(a.mem_mib, b.mem_mib),
        pids_max=_min_opt(a.pids_max, b.pids_max),
        nofile=_min_opt(a.nofile, b.nofile),
    )


def merge_policies(layers: Sequence[SandboxPolicy]) -> SandboxPolicy:
    """Merge policy layers, most general first, so that no layer can widen another.

    An empty sequence yields a policy where every field is unset. The result keeps
    ``None`` for fields that no layer set, so merging is associative.
    """
    merged = SandboxPolicy()
    for layer in layers:
        merged = _combine(merged, layer)
    return merged
