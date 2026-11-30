"""Share submissions: package endpoint files, run local pre-checks, and turn diagnostics returned by the official service back into translatable messages.

Local pre-check uses the same rules as the official service pre-check and the market repo CI: put the files into a
temporary market source directory ``endpoints/<slug>/`` and generate the index; the generator already includes all
market source validation rules (``docs/adr/0078``). Only errors are reported as diagnostics; diagnostics of the
definition validator are split out into ``val_ce_*`` keys, sharing messages with the endpoint page's diagnostic card.
Sharing additionally treats suspected literal credential warnings as blocking diagnostics so credentials are not
published with the definition; request content is published with the definition as is (the whole ComfyUI workflow;
for declarative definitions everything in the submit / poll / result sections except the response extract), and any
key name or URL query parameter name at any level that looks like a credential and still has a literal value after
removing placeholders blocks as well; header values are additionally judged by literal credential shape.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from arcreel_market_core.auth_section import PLACEHOLDER, looks_like_literal_credential
from arcreel_market_core.definition_diagnostics import DefinitionErrorCode, join_path
from arcreel_market_core.endpoint_definition import validate_definition
from arcreel_market_core.market import ENDPOINT_ENTRY_TYPE, GenerateError, MarketIssueCode, build_index
from arcreel_market_core.market.generate import DEFINITION_FILENAME, ENDPOINTS_DIR, ICON_STEM
from arcreel_market_core.market.icon import ICON_FORMATS
from arcreel_market_core.market.issues import message_key
from arcreel_market_core.validation_messages import MessageJoin, MessagePart, MessageRef, Translator, ValidationMessage

SUBMISSION_TYPE = ENDPOINT_ENTRY_TYPE
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
#: A key name counts as a credential if, split by separators and case with plural s removed, it contains one of these
#: fragments; only key names are checked, so long literal values like model file names are unaffected, and key names
#: like ``tokenizer`` do not match. ``Proxy-Authorization`` and ``Set-Cookie`` match by fragment.
CREDENTIAL_NAME_PARTS = frozenset(
    {"apikey", "token", "secret", "password", "passwd", "credential", "authorization", "cookie"}
)
#: Key names of header mappings: values under them are additionally judged by literal credential shape, covering custom header names.
_HEADERS = "headers"
LITERAL_CREDENTIAL_KEY = "market_submission_literal_credential"
#: Sections holding the request content each kind of definition publishes with a share; the ``auth`` section is covered by the definition validator's literal credential check.
_REQUEST_SECTIONS = {"comfyui": ("workflow",), "declarative": ("submit", "poll", "result")}
#: Response extracts in declarative request sections: key is the extract name, value a JSONPath; not part of the request, not scanned.
_RESPONSE_EXTRACT = "extract"
ICON_FILENAMES = frozenset(f"{ICON_STEM}.{extension}" for extension in ICON_FORMATS)


@dataclass(frozen=True)
class SubmissionDiagnostic:
    """One submission diagnostic. ``file`` is relative to the entry directory (empty string when the slug itself is invalid); ``path`` is the location within the file."""

    file: str
    path: str
    message: ValidationMessage

    def to_payload(self, translate: Translator) -> dict[str, str]:
        return {
            "file": self.file,
            "path": self.path,
            "code": self.message.key,
            "message": self.message.render(translate),
        }


def submission_files(definition: Mapping[str, Any], icon: tuple[str, bytes] | None) -> dict[str, bytes]:
    """Files in the entry directory: the definition itself serialised as is, plus an optional icon."""
    files = {DEFINITION_FILENAME: (json.dumps(definition, ensure_ascii=False, indent=2) + "\n").encode()}
    if icon is not None:
        files[icon[0]] = icon[1]
    return files


def check_submission(slug: str, files: Mapping[str, bytes]) -> list[SubmissionDiagnostic]:
    if not SLUG_PATTERN.fullmatch(slug):
        return [
            SubmissionDiagnostic("", "$", ValidationMessage(message_key(MarketIssueCode.SLUG_INVALID), {"value": slug}))
        ]
    directory = f"{ENDPOINTS_DIR}/{slug}/"
    with tempfile.TemporaryDirectory(prefix="arcreel-submission-") as tmp:
        root = Path(tmp)
        entry = root / directory
        entry.mkdir(parents=True)
        for name, content in files.items():
            (entry / name).write_bytes(content)
        try:
            build_index(root, default_name="arcreel-market")
        except GenerateError as exc:
            issues = exc.issues
        else:
            definition = json.loads(files[DEFINITION_FILENAME])
            return [
                SubmissionDiagnostic(DEFINITION_FILENAME, issue.path, issue.message)
                for issue in validate_definition(definition).warnings
                if issue.code is DefinitionErrorCode.AUTH_LITERAL_CREDENTIAL
            ] + [
                SubmissionDiagnostic(DEFINITION_FILENAME, path, ValidationMessage(LITERAL_CREDENTIAL_KEY, {}))
                for path in _request_credentials(definition)
            ]
    diagnostics: list[SubmissionDiagnostic] = []
    for issue in issues:
        detail = issue.params.get("detail")
        message = (
            detail
            if issue.code is MarketIssueCode.DEFINITION_INVALID and isinstance(detail, ValidationMessage)
            else issue.message
        )
        diagnostics.append(SubmissionDiagnostic(issue.file.removeprefix(directory), issue.path, message))
    return diagnostics


def _request_credentials(definition: Mapping[str, Any]) -> Iterator[str]:
    """Locations in the request content whose key name or URL query parameter name looks like a credential and still has a literal value after removing placeholders."""
    for section in _REQUEST_SECTIONS.get(str(definition.get("kind")), ()):
        content = definition.get(section)
        if isinstance(content, Mapping):
            content = {key: value for key, value in content.items() if key != _RESPONSE_EXTRACT}
        yield from _literal_credentials(section, content, named_credential=False, in_headers=False)


def _literal_credentials(path: str, value: Any, *, named_credential: bool, in_headers: bool) -> Iterator[str]:
    """Recursively walk dicts and lists: strings under credential key names (including all nested levels) and URL query
    parameter names in strings that look like credentials match if they have a literal value; strings under header mappings that look like literal credentials match too.
    """
    if isinstance(value, str):
        if (
            (named_credential and _has_literal(value))
            or (in_headers and looks_like_literal_credential(value))
            or any(_names_credential(name) and _has_literal(param) for name, param in _query_params(value))
        ):
            yield path
    elif isinstance(value, Mapping):
        for key, child in value.items():
            name = str(key)
            yield from _literal_credentials(
                join_path(path, name),
                child,
                named_credential=named_credential or _names_credential(name),
                in_headers=in_headers or name == _HEADERS,
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _literal_credentials(
                join_path(path, index), child, named_credential=named_credential, in_headers=in_headers
            )


def _has_literal(template: str) -> bool:
    return bool(PLACEHOLDER.sub("", template).strip())


def _query_params(text: str) -> list[tuple[str, str]]:
    if "?" not in text:
        return []
    try:
        return parse_qsl(urlsplit(text).query, keep_blank_values=True)
    except ValueError:
        return []


def _names_credential(name: str) -> bool:
    words = (
        re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower().replace("api_key", "apikey").replace("api-key", "apikey")
    )
    return any(word.removesuffix("s") in CREDENTIAL_NAME_PARTS for word in re.split(r"[^a-z0-9]+", words))


def remote_diagnostics(params: Mapping[str, Any]) -> list[SubmissionDiagnostic]:
    """``params.diagnostics`` of the official service's ``submission_invalid``; malformed items are skipped."""
    raw = params.get("diagnostics")
    if not isinstance(raw, list):
        return []
    diagnostics: list[SubmissionDiagnostic] = []
    for item in raw:
        message = _message(item)
        if message is None or not isinstance(item.get("file"), str) or not isinstance(item.get("path"), str):
            continue
        diagnostics.append(SubmissionDiagnostic(item["file"], item["path"], message))
    return diagnostics


def _message(value: Any) -> ValidationMessage | None:
    if not isinstance(value, Mapping) or not isinstance(value.get("code"), str):
        return None
    params = value.get("params")
    if not isinstance(params, Mapping):
        return None
    return ValidationMessage(value["code"], {name: _param(item) for name, item in params.items()})


def _param(value: Any) -> Any:
    """Nested ``{code, params}`` in params are messages: translate them first, then substitute into the outer one; lists are restored as fragment sequences."""
    if isinstance(value, list):
        return MessageJoin(tuple(_part(item) for item in value))
    nested = _message(value)
    return nested if nested is not None else value


def _part(value: Any) -> MessagePart:
    if isinstance(value, list):
        return MessageJoin(tuple(_part(item) for item in value))
    nested = _message(value)
    if nested is not None and not nested.params:
        return MessageRef(nested.key)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
