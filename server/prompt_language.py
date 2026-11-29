"""YouReel: the prompt template language per request (owner 2026-11-29: "it need to be a dynamic variable").

A request names the language of the prompt templates it renders with: header ``X-Prompt-Template-Lang: en`` or query
``?prompt_lang=en``. Without either, the environment setting ARCREEL_PROMPT_TEMPLATE_LANG decides (the final switch for
normal use), else zh, upstream's Chinese templates. The value is set with
``use_template_language`` (lib/prompts/prompt_templates/builtin.py) for the whole request, so every prompt rendered while
answering it (previews, routes that build prompts) uses that language. An unknown value is refused with 400, so a
comparison never runs in the wrong language unnoticed.

Pure ASGI, like the other global middleware here: no per-request task group. Generation tasks run later in the queue
worker, outside the request; they follow the environment setting.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable
from urllib.parse import parse_qs

from lib.prompts.prompt_templates.builtin import (
    checked_template_language,
    set_request_template_language,
    set_request_template_project,
)

HEADER = b"x-prompt-template-lang"
QUERY = "prompt_lang"
PROJECT_PREFIX = "/api/v1/projects/"


def _project_of(path: str) -> str | None:
    """The project a request is about (/api/v1/projects/<name>/…), whose template overrides apply."""
    if not path.startswith(PROJECT_PREFIX):
        return None
    name = path[len(PROJECT_PREFIX):].split("/", 1)[0]
    return name or None


class PromptLanguageMiddleware:
    def __init__(self, app):
        self.app = app

    def __call__(self, scope, receive, send) -> Awaitable[None]:
        # A plain function like ServerTimingMiddleware, not a coroutine: while the route runs, no frame of this module
        # is on the stack (the test suite's blocking guard charges a blocking call to the innermost server coroutine;
        # an async wrapper here would be blamed for every route). The language is set in the request's context before
        # the app's coroutine is handed back, and set on every request (None when not asked), so nothing carries over.
        if scope["type"] != "http":
            return self.app(scope, receive, send)
        # the project whose template overrides apply (PROMPT-TEMPLATE-EDITOR.md), set on every request like the language
        set_request_template_project(_project_of(scope.get("path", "")))
        asked = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == HEADER), None)
        if asked is None:
            values = parse_qs(scope.get("query_string", b"").decode("latin-1")).get(QUERY)
            asked = values[0] if values else None
        try:
            set_request_template_language(asked or None)
        except ValueError as exc:
            set_request_template_language(None)
            return _refuse(send, str(exc))
        return self.app(scope, receive, send)


async def _refuse(send, detail: str) -> None:
    body = json.dumps({"detail": detail, "code": "prompt_template_language_invalid"}).encode()
    await send({"type": "http.response.start", "status": 400,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
