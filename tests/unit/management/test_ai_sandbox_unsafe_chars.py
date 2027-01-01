"""Unsafe characters in stored text: C1 controls, bidi overrides and isolates, zero-width marks.

``UNSAFE_CHARS_RE`` is shared by ``scrub_unsafe`` (replaces each with '?') and ``strict_text``
(rejects the value). Each range in the set is tested on its own, and ordinary non-English text
must survive both paths.
"""

import pytest

from services.management.app.api.v1._ai_sandbox_common import (
    BadFieldError,
    scrub_unsafe,
    strict_text,
)

_RANGES = [
    ("\x80", "\x9f"),  # C1 controls
    ("\u061c", "\u061c"),  # Arabic letter mark
    ("\u200b", "\u200b"),  # zero-width space
    ("\u200e", "\u200f"),  # LRM and RLM
    ("\u2028", "\u202e"),  # line and paragraph separators, bidi embeddings and overrides
    ("\u2060", "\u2069"),  # word joiner, invisible operators, bidi isolates
]


def _samples() -> list[str]:
    out: list[str] = []
    for lo, hi in _RANGES:
        out.extend([chr(lo_ord) for lo_ord in range(ord(lo), ord(hi) + 1)])
    out.append("\ufeff")  # byte order mark, zero-width no-break space
    return out


@pytest.mark.parametrize("char", _samples())
def test_scrub_replaces_each_unsafe_character(char: str) -> None:
    """Each unsafe character becomes '?' and the length is kept."""
    assert scrub_unsafe(f"a{char}b") == "a?b"


@pytest.mark.parametrize("char", _samples())
def test_strict_text_rejects_each_unsafe_character(char: str) -> None:
    """A value holding any unsafe character is refused with the field name."""
    with pytest.raises(BadFieldError):
        strict_text("name", f"a{char}b", 50)


@pytest.mark.parametrize(
    "text",
    [
        "Café déjà vu",
        "東京タワー",
        "Привет, мир",
        "مرحبا بالعالم",
        "שלום עולם",
        "नमस्ते",
        "Ελληνικά",
        "한국어 텍스트",
        "naïve résumé 100%",
    ],
)
def test_normal_non_english_text_survives(text: str) -> None:
    """Ordinary non-English text passes through both paths unchanged."""
    assert scrub_unsafe(text) == text
    assert strict_text("name", text, 100) == text


def test_adjacent_safe_characters_are_kept() -> None:
    """The characters just outside each range are not touched."""
    text = "\x7e\xa0\xa1\u1fff\u2000\u200a\u2070\u206f\u202f\u2070\ufefe\uff00"
    assert scrub_unsafe(text) == text
