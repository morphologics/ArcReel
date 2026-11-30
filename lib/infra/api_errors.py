"""Domain exceptions carrying (status_code, i18n key, params).

Conventions:
- the lib / service layer raises with only the i18n key and params, never finished text;
- the app-level exception handler registered by the server (``server/error_handlers.py``) does status code mapping,
  translation per request Accept-Language and redaction in one place; route function bodies keep only the happy path;
- ``str(exc)`` only goes to server logs, never output to clients.
"""

from __future__ import annotations

from typing import Self


class ApiError(Exception):
    """Base class of domain exceptions: the app-level exception handler translates them uniformly into a ``{"detail": ...}`` response.

    ``detail`` is the product-language summary (rendered from i18n key + params), aimed at users; developer-only info such
    as field names, schema and tool identifiers stays out of the summary and goes on the optional ``diagnostic`` instead,
    which the handler appends as a same-named field of the response body when non-empty.

    ``diagnostic`` is deliberately not in the constructor: ``params`` collects render params via ``**kwargs``; if the
    diagnostic also used that keyword space, any render param named ``diagnostic`` would be silently swallowed. Attach it
    with the chained :meth:`with_diagnostic` instead.

    ``diagnostic`` is sent with the response body as is (a note or a structured diagnostic list), so it only holds info the
    request side can restate (field names, schema expectations, raw text of exceptions triggered by client-submitted
    content); server absolute paths, credentials and internal stacks only go to logs.
    """

    def __init__(self, key: str, *, status_code: int, **params: object) -> None:
        super().__init__(key)
        self.key = key
        self.status_code = status_code
        self.params = params
        self.diagnostic: object | None = None

    def with_diagnostic(self, diagnostic: object) -> Self:
        """Attach technical diagnostic info and return self, for ``raise XxxError(key).with_diagnostic(...)``."""
        self.diagnostic = diagnostic
        return self


class BadRequestError(ApiError):
    """Client request error (HTTP 400)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=400, **params)


class UnprocessableError(ApiError):
    """Request format or content cannot be processed (HTTP 422)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=422, **params)


class NotFoundError(ApiError):
    """The requested resource does not exist (HTTP 404)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=404, **params)


class ConflictError(ApiError):
    """Conflicts with the current state of the resource (HTTP 409)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=409, **params)


class BadGatewayError(ApiError):
    """Content returned by upstream is unusable or was not retrieved (HTTP 502)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=502, **params)


class ServiceUnavailableError(ApiError):
    """Service temporarily unavailable (HTTP 503)."""

    def __init__(self, key: str, **params: object) -> None:
        super().__init__(key, status_code=503, **params)
