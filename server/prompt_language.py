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
from urllib.parse import parse_qs

from lib.prompts.prompt_templates.builtin import checked_template_language, use_template_language

HEADER = b"x-prompt-template-lang"
QUERY = "prompt_lang"


class PromptLanguageMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        asked = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == HEADER), None)
        if asked is None:
            values = parse_qs(scope.get("query_string", b"").decode("latin-1")).get(QUERY)
            asked = values[0] if values else None
        if not asked:
            await self.app(scope, receive, send)
            return
        try:
            language = checked_template_language(asked)
        except ValueError as exc:
            body = json.dumps({"detail": str(exc), "code": "prompt_template_language_invalid"}).encode()
            await send({"type": "http.response.start", "status": 400,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        with use_template_language(language):
            await self.app(scope, receive, send)
