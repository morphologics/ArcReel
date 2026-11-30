"""Syntax gate for a restricted subset of RFC 9535 JSONPath.

Every value path in a definition must fall within this subset: starting with ``$``, using only child segments
(``.name`` / ``['name']`` / ``[n]`` including negative indexes / ``[*]`` / ``[a:b]``), with filters only doing ``@``
singular queries and literal comparisons combined with ``&&`` and ``||``, and ``!`` applying only to a parenthesized
group or an existence test. Recursive descent, union selectors, slice step, and function extensions are all rejected:
their behavior diverges among implementations, so whoever writes a definition cannot predict whether the frontend
preview and the backend execution agree. Literals and escapes are tightened per the RFC grammar (no leading zeros,
quotes escaped only inside strings of the same kind), so that a path the gate lets through is not rejected by a strict
runtime implementation.

This module only parses and rejects, and does not evaluate; evaluation is the job of the runtime JSONPath
implementation. The parse result keeps the segment sequence so the validator can tell whether a path contains a
wildcard (an object wildcard takes only the first, and key order may differ between the two ends).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from arcreel_market_core.definition_diagnostics import DefinitionErrorCode

# Escape characters independent of quote kind; ``'`` and ``"`` can be escaped only inside a string of the same quote kind, added per string.
_ESCAPES = frozenset({"n", "t", "r", "b", "f", "/", "\\"})
_COMPARISON_OPERATORS = ("==", "!=", "<=", ">=", "<", ">")
_LITERAL_KEYWORDS = ("true", "false", "null")

# RFC 9535 ``S``: only space, tab, LF, CR. `str.isspace` also accepts ``\v`` / ``\f`` / ``\xa0``,
# and using it as the gate would let through paths that a conforming evaluator rejects.
_RFC_BLANK = frozenset({" ", "\t", "\n", "\r"})


class SegmentKind(StrEnum):
    NAME = "name"
    INDEX = "index"
    WILDCARD = "wildcard"
    SLICE = "slice"
    FILTER = "filter"


@dataclass(frozen=True)
class PathSegment:
    """One child segment. The gate only cares which kind of selector it is; the concrete selected key or index belongs to the evaluator."""

    kind: SegmentKind


@dataclass(frozen=True)
class ParsedJsonPath:
    source: str
    segments: tuple[PathSegment, ...]

    @property
    def has_wildcard(self) -> bool:
        return any(segment.kind is SegmentKind.WILDCARD for segment in self.segments)


class JsonPathSubsetError(ValueError):
    """The path falls outside the subset. ``code`` goes straight into the diagnostic, and ``position`` is the offending character number, counted from 1."""

    def __init__(self, code: DefinitionErrorCode, position: int, source: str) -> None:
        super().__init__(f"{source!r}[{position}]: {code.value}")
        self.code = code
        self.position = position
        self.source = source


def parse_json_path(source: object) -> ParsedJsonPath:
    """Parses one path, raising :class:`JsonPathSubsetError` as soon as it leaves the subset."""
    if not isinstance(source, str):
        raise JsonPathSubsetError(DefinitionErrorCode.JSONPATH_NOT_A_STRING, 1, str(source))
    # Trim leading/trailing only by the RFC's S: `str.strip` also strips U+00A0 / U+0085, which are valid member-name characters,
    # so a path ending in `$.foo ` would be wrongly reported as having leading/trailing whitespace.
    if source and (source[0] in _RFC_BLANK or source[-1] in _RFC_BLANK):
        raise JsonPathSubsetError(DefinitionErrorCode.JSONPATH_SURROUNDING_WHITESPACE, 1, source)
    return _Parser(source).parse()


def _is_ascii_digit(char: str) -> bool:
    """RFC 9535 indexes and numeric literals accept only ASCII digits; `str.isdigit` also accepts Arabic-Indic digits and others."""
    return "0" <= char <= "9"


def _is_extended(char: str) -> bool:
    """``%x80-10FFFF`` in an RFC 9535 name: surrogate code points are not in it, and a lone one is not a valid code point."""
    return ord(char) > 127 and not 0xD800 <= ord(char) <= 0xDFFF


def _is_name_start(char: str) -> bool:
    return char.isalpha() or char == "_" or _is_extended(char)


def _is_name_char(char: str) -> bool:
    return char.isalnum() or char == "_" or _is_extended(char)


class _Parser:
    """Hand-written recursive-descent parser: every banned construct maps to an explicit diagnostic code, rather than a generic syntax error."""

    def __init__(self, source: str) -> None:
        self._source = source
        self._pos = 0

    def _eof(self) -> bool:
        return self._pos >= len(self._source)

    def _peek(self, offset: int = 0) -> str:
        index = self._pos + offset
        return self._source[index] if index < len(self._source) else ""

    def _skip_whitespace(self) -> None:
        while not self._eof() and self._peek() in _RFC_BLANK:
            self._pos += 1

    def _fail(self, code: DefinitionErrorCode) -> JsonPathSubsetError:
        return JsonPathSubsetError(code, self._pos + 1, self._source)

    def parse(self) -> ParsedJsonPath:
        if self._peek() != "$":
            raise self._fail(DefinitionErrorCode.JSONPATH_MISSING_ROOT)
        self._pos += 1
        segments: list[PathSegment] = []
        self._skip_whitespace()
        while not self._eof():
            if self._peek() == ".":
                segments.append(self._parse_dot_segment())
            elif self._peek() == "[":
                segments.append(self._parse_bracket_segment())
            else:
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
            self._skip_whitespace()
        return ParsedJsonPath(self._source, tuple(segments))

    def _parse_dot_segment(self) -> PathSegment:
        if self._peek(1) == ".":
            raise self._fail(DefinitionErrorCode.JSONPATH_RECURSIVE_DESCENT)
        self._pos += 1
        if self._peek() == "*":
            self._pos += 1
            return PathSegment(SegmentKind.WILDCARD)
        self._read_shorthand()
        return PathSegment(SegmentKind.NAME)

    def _parse_bracket_segment(self) -> PathSegment:
        self._pos += 1
        self._skip_whitespace()
        char = self._peek()
        if char in {"'", '"'}:
            self._read_quoted()
            segment = PathSegment(SegmentKind.NAME)
        elif char == "*":
            self._pos += 1
            segment = PathSegment(SegmentKind.WILDCARD)
        elif char == "?":
            self._pos += 1
            segment = self._parse_filter()
        elif char == ":" or char == "-" or _is_ascii_digit(char):
            segment = self._parse_index_or_slice(char)
        else:
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        self._skip_whitespace()
        if self._peek() == ",":
            raise self._fail(DefinitionErrorCode.JSONPATH_UNION)
        if self._peek() != "]":
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        self._pos += 1
        return segment

    def _parse_index_or_slice(self, first: str) -> PathSegment:
        if first != ":":
            self._read_int()
        self._skip_whitespace()
        if self._peek() != ":":
            return PathSegment(SegmentKind.INDEX)
        self._pos += 1
        self._skip_whitespace()
        if self._peek() == "-" or _is_ascii_digit(self._peek()):
            self._read_int()
            self._skip_whitespace()
        if self._peek() == ":":
            self._pos += 1
            self._skip_whitespace()
            if self._peek() == "-" or _is_ascii_digit(self._peek()):
                raise self._fail(DefinitionErrorCode.JSONPATH_SLICE_STEP)
        return PathSegment(SegmentKind.SLICE)

    def _read_shorthand(self) -> None:
        if self._eof() or not _is_name_start(self._peek()):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        while not self._eof() and _is_name_char(self._peek()):
            self._pos += 1

    def _read_quoted(self) -> None:
        """Quoted name selector. The escape set is split by quote kind: a single-quoted string can escape only ``'``, and a double-quoted string only ``"``."""
        quote = self._peek()
        allowed = _ESCAPES | {quote}
        self._pos += 1
        while not self._eof() and self._peek() != quote:
            if self._peek() != "\\":
                # A lone surrogate code point is not a valid code point: after JSON decoding it arrives as a bare character, which the escape check cannot see.
                if self._peek() < " " or "\ud800" <= self._peek() <= "\udfff":
                    raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
                self._pos += 1
                continue
            self._pos += 1
            escape = self._peek()
            self._pos += 1
            if escape == "u":
                self._read_unicode_escape()
            elif escape not in allowed:
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        if self._eof():
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        self._pos += 1

    def _read_unicode_escape(self) -> None:
        """A Unicode ``uXXXX`` escape (after the backslash): a high surrogate must be immediately followed by a low-surrogate escape, and either half alone is not a valid code point."""
        code = self._read_four_hex()
        if 0xDC00 <= code <= 0xDFFF:
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        if 0xD800 <= code <= 0xDBFF:
            if self._source[self._pos : self._pos + 2] != "\\u":
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
            self._pos += 2
            if not 0xDC00 <= self._read_four_hex() <= 0xDFFF:
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)

    def _read_four_hex(self) -> int:
        digits = self._source[self._pos : self._pos + 4]
        if len(digits) < 4 or any(char not in "0123456789abcdefABCDEF" for char in digits):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        self._pos += 4
        return int(digits, 16)

    def _read_int(self) -> None:
        """Index and slice endpoints: ``-`` is optional, no leading zeros other than a single ``0``, and ``-0`` is not a valid index."""
        start = self._pos
        if self._peek() == "-":
            self._pos += 1
        if self._eof() or not _is_ascii_digit(self._peek()):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        while not self._eof() and _is_ascii_digit(self._peek()):
            self._pos += 1
        digits = self._source[start : self._pos].lstrip("-")
        if (self._source[start] == "-" and digits == "0") or (len(digits) > 1 and digits.startswith("0")):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)

    def _read_number(self) -> None:
        """Numeric literal in a filter: the integer part likewise forbids leading zeros, and the decimal point and exponent must be followed by digits."""
        if self._peek() == "-":
            self._pos += 1
        if self._eof() or not _is_ascii_digit(self._peek()):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        if self._peek() == "0":
            self._pos += 1
        else:
            self._read_digits()
        if self._peek() == ".":
            self._pos += 1
            self._read_digits()
        if self._peek() in {"e", "E"}:
            self._pos += 1
            if self._peek() in {"+", "-"}:
                self._pos += 1
            self._read_digits()

    def _read_digits(self) -> None:
        if self._eof() or not _is_ascii_digit(self._peek()):
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        while not self._eof() and _is_ascii_digit(self._peek()):
            self._pos += 1

    def _parse_filter(self) -> PathSegment:
        self._parse_or()
        self._skip_whitespace()
        return PathSegment(SegmentKind.FILTER)

    def _parse_or(self) -> None:
        self._parse_and()
        self._skip_whitespace()
        while self._source.startswith("||", self._pos):
            self._pos += 2
            self._parse_and()
            self._skip_whitespace()

    def _parse_and(self) -> None:
        self._parse_basic()
        self._skip_whitespace()
        while self._source.startswith("&&", self._pos):
            self._pos += 2
            self._parse_basic()
            self._skip_whitespace()

    def _parse_basic(self) -> None:
        """Negation can apply only to a parenthesized group or an existence test; to negate a comparison, add parentheses yourself."""
        self._skip_whitespace()
        negated = self._peek() == "!"
        if negated:
            self._pos += 1
            self._skip_whitespace()
        if self._peek() == "(":
            self._pos += 1
            self._parse_or()
            self._skip_whitespace()
            if self._peek() != ")":
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
            self._pos += 1
            return
        is_query = self._peek() == "@"
        self._parse_operand()
        self._skip_whitespace()
        if self._source.startswith("=~", self._pos):
            raise self._fail(DefinitionErrorCode.JSONPATH_REGEX_OPERATOR)
        operator = next((op for op in _COMPARISON_OPERATORS if self._source.startswith(op, self._pos)), None)
        if operator is None:
            if not is_query:
                raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
            return
        if negated:
            raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
        self._pos += len(operator)
        self._skip_whitespace()
        self._parse_operand()

    def _parse_operand(self) -> None:
        if self._peek() == "@":
            self._parse_singular_query()
            return
        self._parse_literal()

    def _parse_singular_query(self) -> None:
        self._pos += 1
        while True:
            # RFC `singular-query-segments = *(S (name-segment / index-segment))`: whitespace is allowed before a segment.
            # When it is not a segment start, move the cursor back and leave the following whitespace to the caller (the part before a comparison operator).
            before_blank = self._pos
            self._skip_whitespace()
            if self._peek() not in {".", "["}:
                self._pos = before_blank
                return
            if self._peek() == ".":
                if self._peek(1) == ".":
                    raise self._fail(DefinitionErrorCode.JSONPATH_RECURSIVE_DESCENT)
                self._pos += 1
                if self._peek() == "*":
                    raise self._fail(DefinitionErrorCode.JSONPATH_FILTER_NON_SINGULAR)
                self._read_shorthand()
                continue
            if self._peek() == "[":
                self._pos += 1
                self._skip_whitespace()
                if self._peek() in {"'", '"'}:
                    self._read_quoted()
                elif self._peek() == "-" or _is_ascii_digit(self._peek()):
                    self._read_int()
                else:
                    raise self._fail(DefinitionErrorCode.JSONPATH_FILTER_NON_SINGULAR)
                self._skip_whitespace()
                # After a name/index, `:` is a slice and `,` is a union; both produce multiple values, so like `@.*` they are not singular.
                if self._peek() in {":", ","}:
                    raise self._fail(DefinitionErrorCode.JSONPATH_FILTER_NON_SINGULAR)
                if self._peek() != "]":
                    raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
                self._pos += 1

    def _parse_literal(self) -> None:
        char = self._peek()
        if char in {"'", '"'}:
            self._read_quoted()
            return
        if char == "-" or _is_ascii_digit(char):
            self._read_number()
            return
        for keyword in _LITERAL_KEYWORDS:
            if self._source.startswith(keyword, self._pos):
                self._pos += len(keyword)
                return
        if char == "$":
            raise self._fail(DefinitionErrorCode.JSONPATH_FILTER_ROOT_REFERENCE)
        if _is_name_start(char or " "):
            raise self._fail(DefinitionErrorCode.JSONPATH_FUNCTION_EXTENSION)
        raise self._fail(DefinitionErrorCode.JSONPATH_SYNTAX)
