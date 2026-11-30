"""Template primitives for the ``auth`` section, and the semantic checks shared by both ``kind`` values.

The ``auth`` section of declarative definitions and ComfyUI definitions has the same schema and the same rendering semantics: two tables,
``headers`` and ``query``, whose values are templates, and credentials appear only as the ``api_key`` placeholder. The two kinds differ in one respect only:
which variables are accepted besides ``api_key`` (in a declarative auth section base variables such as ``base_url`` are also usable, while ComfyUI's accepts only ``api_key``).
So the caller supplies the variable scope via ``variable_issues``; the other three checks (malformed placeholder, literal credential, duplicate header name)
are independent of kind and live here, read by both sides.

This module is at the package top level rather than inside ``endpoint_definition``: the comfyui subpackage is bound by the import contract of
"no dependency on the declarative runtime" and cannot reach any implementation in that package; like ``definition_diagnostics`` and
``definition_schema_errors``, it is a leaf that both kinds depend on downward.

Rendering lives here for the same reason: the ComfyUI client must render the same ``auth`` section into real request headers and query parameters,
and the declarative template engine is on the side it cannot reach. This way the credential syntax and its validation do not each hold
their own understanding of what a legal placeholder is.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from arcreel_market_core.definition_diagnostics import DefinitionErrorCode, DefinitionIssue, join_path

API_KEY_VARIABLE = "api_key"

# Legal placeholder: ``{{ variable }}``, where the variable name may be dot-separated (``inputs.first_frame``).
PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\s*\}\}")

# Every ``{{`` in a template. One that does not land at the start of :data:`PLACEHOLDER` is malformed: the format accepts only bare variables;
# filters, subscripts, expressions and unclosed opening braces are not placeholders, and would be sent to the provider as-is at render time.
_PLACEHOLDER_OPEN = re.compile(r"\{\{")

# What a credential looks like: a 20+ character token string containing digits (the common shape of API keys / JWTs / base64). Version numbers and fixed
# fields, being short static values, do not match; a false positive costs only a warning that does not block saving.
_CREDENTIAL_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{20,}")

_AUTH_GROUPS = ("headers", "query")


def placeholder_names(text: str) -> list[str]:
    """Variable names of all legal placeholders in the template, in order of appearance."""
    return PLACEHOLDER.findall(text)


def malformed_placeholders(text: str) -> list[str]:
    """Every ``{{`` fragment that is not a legal placeholder, taken up to the nearest ``}}`` (or to the end of the string if none)."""
    valid_starts = {match.start() for match in PLACEHOLDER.finditer(text)}
    fragments: list[str] = []
    for match in _PLACEHOLDER_OPEN.finditer(text):
        if match.start() in valid_starts:
            continue
        closing = text.find("}}", match.start())
        fragments.append(text[match.start() : closing + 2] if closing != -1 else text[match.start() :])
    return fragments


def looks_like_literal_credential(template: str) -> bool:
    """Whether the literal part left after stripping placeholders from an auth value looks like a directly written credential.

    Credentials appearing as the api_key placeholder is the precondition for stripping credentials on export; a literal credential would leak
    as-is through export and "copy as mine", and can only be flagged by shape recognition.
    """
    literal = PLACEHOLDER.sub(" ", template)
    return any(any(ch.isdigit() for ch in token) for token in _CREDENTIAL_TOKEN.findall(literal))


def auth_templates(auth: Mapping[str, Any]) -> Iterator[tuple[str, str, str, str]]:
    """Every template value in the ``auth`` section: ``(table, key, locator path, template)``.

    The key and the locator path are both given: header names may contain dots, and deriving the key from the last path segment would truncate ``X-Trace.Id`` to
    ``Id``.
    """
    for group in _AUTH_GROUPS:
        values: Mapping[str, Any] = auth.get(group) or {}
        for name, template in values.items():
            yield group, str(name), join_path(join_path("auth", group), str(name)), str(template)


def declares_credentials(auth: Mapping[str, Any]) -> bool:
    """Whether this section will actually send credentials.

    Counted by whether the two tables have entries, not by the ``auth`` object itself: ``{"headers": {}}`` sends not a single header,
    equivalent to the whole section being absent. :func:`check_auth_section` and :func:`render_auth` both use this measure, so
    "does this definition need an api_key" must too.
    """
    return any(True for _ in auth_templates(auth))


def duplicate_header_issues(path: str, headers: Mapping[str, Any]) -> Iterator[DefinitionIssue]:
    """Keys in the same header table that differ only in case: HTTP header names are case-insensitive, so both would be sent."""
    seen: dict[str, str] = {}
    for name in headers:
        first = seen.setdefault(name.lower(), name)
        if first != name:
            yield DefinitionIssue(
                join_path(path, name),
                DefinitionErrorCode.HEADER_NAME_DUPLICATE,
                {"header": name, "first": first},
            )


@dataclass(frozen=True)
class AuthIssues:
    """Output of one ``auth`` section check, in two columns by severity: a literal credential only warns and does not block saving."""

    errors: tuple[DefinitionIssue, ...] = ()
    warnings: tuple[DefinitionIssue, ...] = ()


def check_auth_section(
    auth: Mapping[str, Any],
    *,
    variable_issues: Callable[[str, str], Iterable[DefinitionIssue]],
) -> AuthIssues:
    """Run all semantic rules for the ``auth`` section.

    ``variable_issues(path, name)`` is the caller's variable scope check for its kind, called only on variables other than ``api_key``:
    ``api_key`` is always legal in an auth section, and whether it appears decides the last rule, "a non-empty auth must reference a
    credential"; keeping that rule in each kind would let the two sides drift apart on what counts as the credential being written.

    "Non-empty" is counted by whether the two tables have entries, not by the ``auth`` object itself: ``{"headers": {}}`` sends not a single
    header, equivalent to the whole section being absent.
    """
    errors: list[DefinitionIssue] = []
    warnings: list[DefinitionIssue] = []
    references_api_key = False
    for _group, _name, path, template in auth_templates(auth):
        errors.extend(
            DefinitionIssue(path, DefinitionErrorCode.MALFORMED_PLACEHOLDER, {"fragment": fragment})
            for fragment in malformed_placeholders(template)
        )
        for name in placeholder_names(template):
            if name == API_KEY_VARIABLE:
                references_api_key = True
                continue
            errors.extend(variable_issues(path, name))
        if looks_like_literal_credential(template):
            warnings.append(DefinitionIssue(path, DefinitionErrorCode.AUTH_LITERAL_CREDENTIAL))
    errors.extend(duplicate_header_issues(join_path("auth", "headers"), auth.get("headers") or {}))
    if declares_credentials(auth) and not references_api_key:
        errors.append(DefinitionIssue("auth", DefinitionErrorCode.AUTH_WITHOUT_API_KEY))
    return AuthIssues(tuple(errors), tuple(warnings))


def render_auth(auth: Mapping[str, Any], *, api_key: str) -> tuple[dict[str, str], dict[str, str]]:
    """Render the ``auth`` section into the ``(headers, query)`` that will actually be sent.

    The section is not rendered when ``api_key`` is empty: ComfyUI has no native auth, credentials are needed only in deployments behind a reverse proxy, and sending
    an empty credential such as ``Authorization: Bearer `` would make the proxy reject with 401 a request that should have been let through.

    Variables other than ``api_key`` are rejected at save time by the validator's rules (a ComfyUI auth section accepts only this one), so no
    general template evaluation is done here; if a placeholder does slip through, leaving it in the value as-is makes it easier to see which spot was written wrong than replacing it with an empty string.
    """
    if not api_key:
        return {}, {}
    rendered: dict[str, dict[str, str]] = {"headers": {}, "query": {}}
    for group, name, _path, template in auth_templates(auth):
        rendered[group][name] = PLACEHOLDER.sub(
            lambda match: api_key if match.group(1) == API_KEY_VARIABLE else match.group(0), template
        )
    return rendered["headers"], rendered["query"]
