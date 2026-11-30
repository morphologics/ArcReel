"""The single mapping from SDK result messages to ArcReel session final states."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from server.agent_runtime.models import SessionStatus

_SESSION_STATUSES = frozenset({"idle", "running", "completed", "error", "interrupted"})


def resolve_result_status(
    message: Mapping[str, Any],
    *,
    interrupt_requested: bool = False,
    preempted: bool = False,
) -> SessionStatus:
    """Map a result to the session final state; user interruption takes precedence over the SDK's generic error final
    state.

    ``preempted``: a send-now message has not yet been accepted. The turn the CLI interrupted for it still reports
    success and can only be recognized by an ``aborted_*`` ``terminal_reason``; it is recorded as interrupted, same
    as a user stop.
    """
    explicit = str(message.get("session_status") or "").strip().lower()
    if explicit in _SESSION_STATUSES:
        return cast(SessionStatus, explicit)
    if preempted and str(message.get("terminal_reason") or "").startswith("aborted_"):
        return "interrupted"
    subtype = str(message.get("subtype") or "").strip().lower()
    is_error = bool(message.get("is_error")) or subtype.startswith("error")
    if interrupt_requested and (subtype in {"interrupted", "interrupt"} or is_error):
        return "interrupted"
    return "error" if is_error else "completed"


def result_indicates_error(message: Mapping[str, Any]) -> bool:
    """Decide whether it is a failure only from the structured markers the SDK has given, without interpreting the
    error cause.
    """
    return resolve_result_status(message) == "error"
