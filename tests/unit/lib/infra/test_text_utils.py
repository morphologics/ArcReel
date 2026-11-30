"""text_utils unit tests: strip_json_code_fences covers case variants, bare JSON, opening/closing fence only, whitespace and similar inputs; normalize_newlines covers three kinds of newline."""

import json

import pytest

from lib.infra.text_utils import normalize_newlines, strip_json_code_fences


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"a": 1}\n```',
        '```JSON\n{"a": 1}\n```',
        '```Json\n{"a": 1}\n```',
        '```jSoN\n{"a": 1}\n```',
        '``` json\n{"a": 1}\n```',
        '```  JSON\n{"a": 1}\n```',
        '```\n{"a": 1}\n```',
        '{"a": 1}',
        '  ```json\n{"a": 1}\n```  ',
        '\n\n```json\n{"a": 1}\n```\n\n',
    ],
)
def test_stripped_output_parses_as_json(raw: str) -> None:
    """After stripping, the result must parse via json.loads into an equivalent object."""
    assert json.loads(strip_json_code_fences(raw)) == {"a": 1}


def test_only_opening_fence() -> None:
    """Only an opening fence marker: parseable after removing the opening prefix."""
    assert json.loads(strip_json_code_fences('```json\n{"a": 1}')) == {"a": 1}


def test_only_opening_fence_no_language() -> None:
    """Only an opening fence marker without a language tag."""
    assert json.loads(strip_json_code_fences('```\n{"a": 1}')) == {"a": 1}


def test_only_closing_fence() -> None:
    """Only a closing fence marker: parseable after removing the trailing ```."""
    assert json.loads(strip_json_code_fences('{"a": 1}\n```')) == {"a": 1}


def test_bare_json_untouched() -> None:
    """Bare JSON without fences only gets both ends stripped; the content is unchanged."""
    assert strip_json_code_fences('  {"a": 1}  ') == '{"a": 1}'


def test_case_insensitive_opening_marker() -> None:
    """Case variants of the opening marker all strip the 7-character prefix, leaving no language tag in the body."""
    assert strip_json_code_fences('```JSON\n{"a": 1}\n```').startswith("{")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\r\nb\r\n", "a\nb\n"),
        ("a\rb\r", "a\nb\n"),
        ("a\nb\n", "a\nb\n"),
        ("a\r\n\rb", "a\n\nb"),
    ],
)
def test_normalize_newlines_unifies_every_line_ending(raw: str, expected: str) -> None:
    assert normalize_newlines(raw) == expected
