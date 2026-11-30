"""One submitted ComfyUI execution: the outbound destination check on the path that stops the remote.

Polling, fetching and stopping are covered by the two backends' cases through their own channels; this
file only holds the cells the backends cannot reach. The generation path and the stop share one base URL,
and when the base URL falls in a denied network range the submit is blocked first, so the stop is never
reached.
"""

from __future__ import annotations

import httpx

from lib.custom_provider.comfyui.comfyui_client import ComfyuiClient
from lib.custom_provider.comfyui.comfyui_execution import ComfyuiExecution
from tests.factories import comfyui_endpoint_definition
from tests.http_capture import capture_http

METADATA_BASE_URL = "http://169.254.169.254"


async def test_a_stop_toward_a_metadata_address_is_never_sent():
    """Stopping goes through the same destination check as generation; when refused it only logs,
    best-effort, and does not raise.
    """
    definition = comfyui_endpoint_definition()
    execution = ComfyuiExecution(
        client=ComfyuiClient(base_url=METADATA_BASE_URL, api_key="", definition=definition),
        definition=definition,
        media_type="video",
    )
    with capture_http() as router:
        version = router.get(f"{METADATA_BASE_URL}/system_stats").mock(
            return_value=httpx.Response(200, json={"system": {"comfyui_version": "0.26.0"}})
        )
        cancel = router.post(f"{METADATA_BASE_URL}/api/jobs/p-1/cancel").mock(return_value=httpx.Response(200, json={}))
        queue = router.get(f"{METADATA_BASE_URL}/queue").mock(return_value=httpx.Response(200, json={}))

        await execution.stop_remote("p-1")

    assert version.call_count == 0
    assert cancel.call_count == 0
    assert queue.call_count == 0
