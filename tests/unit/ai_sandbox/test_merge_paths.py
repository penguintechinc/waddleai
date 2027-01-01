"""Tests for the path intersection used when merging filesystem layers.

The reference below is the original pairwise definition. The production code must
return the same result, but in work that grows with the total number of path segments
rather than with the product of the two list sizes.
"""

from __future__ import annotations

import random

import pytest

from shared.ai_sandbox import merge as merge_mod
from shared.ai_sandbox.merge import _intersect_paths, path_contains

_SEGMENTS = ["work", "workshop", "app", "x", "proj"]


def _reference_intersect(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    """Pairwise definition: keep the deeper path of each containing pair."""
    kept: set[str] = set()
    for a in left:
        for b in right:
            if path_contains(a, b):
                kept.add(b)
            elif path_contains(b, a):
                kept.add(a)
    return tuple(sorted(kept))


def _random_path(rng: random.Random) -> str:
    """Generate a normalised absolute or home-relative path, including roots."""
    root = rng.choice(["/", "~/"])
    depth = rng.randint(0, 3)
    segs = [rng.choice(_SEGMENTS) for _ in range(depth)]
    return root + "/".join(segs) if segs else root


def _random_list(rng: random.Random) -> tuple[str, ...]:
    """Generate a sorted, unique list of random paths."""
    return tuple(sorted({_random_path(rng) for _ in range(rng.randint(0, 12))}))


@pytest.mark.parametrize("seed", range(300))
def test_intersection_matches_pairwise_reference_on_random_lists(seed: int) -> None:
    """Seeded random lists with nested, root and look-alike paths give the same result."""
    rng = random.Random(seed)  # noqa: S311 - seeded test data
    left, right = _random_list(rng), _random_list(rng)
    got = _intersect_paths(left, right)
    assert got == _reference_intersect(left, right)
    assert list(got) == sorted(set(got))


@pytest.mark.parametrize(
    "left,right,expected",
    [
        (("~/",), ("/",), ()),
        (("/",), ("~/",), ()),
        (("/",), ("/work/app",), ("/work/app",)),
        (("~/",), ("~/proj/x",), ("~/proj/x",)),
        (("/work",), ("/workshop",), ()),
        (("/workshop",), ("/work",), ()),
        (("/work",), ("/work/app", "/workshop"), ("/work/app",)),
        (("/work/app",), ("/work",), ("/work/app",)),
        (("/work", "/work/app"), ("/work/app/x",), ("/work/app/x",)),
        (("/",), ("/",), ("/",)),
    ],
)
def test_root_and_lookalike_cases(
    left: tuple[str, ...], right: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Whole segments only; "/" and "~/" never cover each other."""
    assert _intersect_paths(left, right) == expected
    assert _intersect_paths(right, left) == _reference_intersect(right, left)


def test_intersection_work_grows_with_segments_not_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two 500-entry lists are intersected with a bounded number of segment splits.

    The pairwise loop splits both paths of every pair, which is about half a million
    calls here. The bound below is a fixed multiple of the input size, so the test does
    not depend on timing.
    """
    calls = 0
    real = merge_mod._segments

    def counting(path: str) -> tuple[str, tuple[str, ...]]:
        """Count each split and delegate to the real function."""
        nonlocal calls
        calls += 1
        return real(path)

    monkeypatch.setattr(merge_mod, "_segments", counting)
    left = tuple(sorted(f"/w{i}/a/b" for i in range(500)))
    right = tuple(sorted(f"/w{i}/a/b/c" for i in range(500)))
    got = _intersect_paths(left, right)
    assert got == right
    assert calls <= 4 * (len(left) + len(right))
