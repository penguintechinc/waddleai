"""Tests for the entry-count and path-length caps on the filesystem section."""

from __future__ import annotations

import pytest

from shared.ai_sandbox.document import PolicyError, parse_policy

FIELDS = ["read_only", "read_write", "deny"]


def _fs(field: str, paths: list[str]) -> dict[str, object]:
    """Build a document whose filesystem section holds ``paths`` under ``field``."""
    return {"version": 1, "filesystem": {field: paths}}


@pytest.mark.parametrize("field", FIELDS)
def test_five_hundred_entries_are_accepted(field: str) -> None:
    """The entry cap is inclusive: 500 paths in one field parse."""
    paths = [f"/p{i}" for i in range(500)]
    policy = parse_policy(_fs(field, paths))
    assert len(getattr(policy, field) or ()) == 500


@pytest.mark.parametrize("field", FIELDS)
def test_five_hundred_and_one_entries_are_rejected(field: str) -> None:
    """One entry over the cap is rejected and the error names the field."""
    paths = [f"/p{i}" for i in range(501)]
    with pytest.raises(PolicyError) as err:
        parse_policy(_fs(field, paths))
    assert err.value.path == f"filesystem.{field}"


@pytest.mark.parametrize("field", FIELDS)
def test_path_of_4096_characters_is_accepted(field: str) -> None:
    """A path of exactly 4096 characters is inside the length cap."""
    path = "/" + "a" * 4095
    assert len(path) == 4096
    policy = parse_policy(_fs(field, [path]))
    assert getattr(policy, field) == (path,)


@pytest.mark.parametrize("field", FIELDS)
def test_path_of_4097_characters_is_rejected(field: str) -> None:
    """One character over the length cap is rejected with the entry path."""
    path = "/" + "a" * 4096
    with pytest.raises(PolicyError) as err:
        parse_policy(_fs(field, [path]))
    assert err.value.path == f"filesystem.{field}[0]"


@pytest.mark.parametrize("field", FIELDS)
def test_home_relative_path_of_4097_characters_is_rejected(field: str) -> None:
    """The length cap applies to ``~/`` paths as well as absolute ones."""
    path = "~/" + "a" * 4095
    assert len(path) == 4097
    with pytest.raises(PolicyError) as err:
        parse_policy(_fs(field, [path]))
    assert err.value.path == f"filesystem.{field}[0]"
