"""Reading, parsing and control requests for raw CLI frames: the private claude-agent-sdk entry points ArcReel depends
on are concentrated here.

``ClaudeSDKClient.receive_messages()`` hands each frame to the SDK's message parser, and frames the parser does not
recognize (such as ``command_lifecycle``) are dropped. So the actor reads Query's raw frame stream, recognizes
``command_lifecycle`` itself, and still passes the other frames to the SDK parser to turn into SDK messages.

None of the SDK entry points used here are public: Query's raw frame stream (``client._query.receive_messages()``),
the message parser (``parse_message``) and the control request entry (``Query._send_control_request``). If they
break after an SDK upgrade, the contract tests in ``tests/unit/server/agent_runtime/test_sdk_frames.py`` will fail.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args

from claude_agent_sdk import Message
from claude_agent_sdk._internal.message_parser import parse_message

logger = logging.getLogger(__name__)

CommandLifecycleState = Literal["queued", "started", "completed", "cancelled", "discarded", "refused"]
_LIFECYCLE_STATES = frozenset(get_args(CommandLifecycleState))


@dataclass(frozen=True)
class CommandLifecycle:
    """Where a command in the CLI command queue ended up; ``command_uuid`` is the user message uuid carried when it was
    sent.

    ``queued``: entered the CLI command queue; ``started``: merged into a turn; after that there is exactly one
    final state (``completed`` / ``cancelled`` / ``discarded`` / ``refused``). Messages sent without a uuid have no
    such frames.
    """

    command_uuid: str
    state: CommandLifecycleState


def raw_frames(client: Any) -> AsyncIterator[dict[str, Any]]:
    """Raw frame stream of a connected client: control frames are already consumed by Query, the other frames are
    yielded in CLI output order.

    The stream ends after the CLI exits; when Query receives an error frame it raises the matching exception.
    """
    return client._query.receive_messages()


def parse_frame(frame: dict[str, Any]) -> CommandLifecycle | Message | None:
    """Turn one raw frame back into a ``CommandLifecycle`` or an SDK message; return None for unrecognized frames.

    Consistent with how the SDK parser treats unknown frames, a ``command_lifecycle`` frame with an unknown status
    is also dropped, so a new CLI status does not make the session exit.
    """
    if frame.get("type") == "command_lifecycle":
        command_uuid = frame.get("command_uuid")
        state = frame.get("state")
        if not isinstance(command_uuid, str) or state not in _LIFECYCLE_STATES:
            logger.debug("Skipping unrecognized command_lifecycle frame: %s", frame)
            return None
        return CommandLifecycle(command_uuid=command_uuid, state=cast(CommandLifecycleState, state))
    return parse_message(frame)


async def cancel_async_message(client: Any, message_uuid: str) -> bool:
    """Withdraw from the CLI command queue a user message not yet merged into a turn; return False if it was already
    taken or never sent.

    Like other client calls, only call this inside the session's SessionActor.
    """
    response = await client._query._send_control_request(
        {"subtype": "cancel_async_message", "message_uuid": message_uuid}
    )
    return response.get("cancelled") is True
