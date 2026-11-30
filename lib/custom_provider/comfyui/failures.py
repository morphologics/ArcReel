"""Failure carrier and failure codes of the ComfyUI channel.

One exception type spans construction time and execution time: both stages are within the same generation, and the stored
shape (stable ``code`` + serializable ``params``) and read-side rendering path are the same; splitting into two types would
only add a slot each to the worker's exception union and ``call_failure``'s classification, with nowhere branching on type.

``code`` must be registered in ``FAILURE_CODE_KEYS`` of ``lib.generation.task_failure`` and ``_TASK_FAILURE_ACTIONS`` of
``lib.generation.generation_result``, otherwise the worker downgrades to raw text when encoding the failure reason.
"""

from __future__ import annotations

from typing import Any

#: Asset upload failed: an address, credential or disk problem; resending the same request might just work.
UPLOAD_FAILED = "comfyui_upload_failed"

#: ComfyUI rejected this workflow (400, or 200 with non-empty ``node_errors``): missing model, parameter out of range, node doesn't exist.
NODE_ERRORS = "comfyui_node_errors"

#: Submit succeeded once, but there is no record in history, and neither running nor pending of ``/queue`` contains this id.
#: A server restart drops the queue together with executions not yet written to history; this is the only shape of that visible to the client.
JOB_LOST = "comfyui_job_lost"

#: A node raised an exception during execution (the last event of ``status.messages`` is ``execution_error``).
EXECUTION_ERROR = "comfyui_execution_error"

#: Execution was interrupted (the last event of ``status.messages`` is ``execution_interrupted``): someone pressed cancel in
#: ComfyUI, or another client sent ``/interrupt``.
INTERRUPTED = "comfyui_interrupted"

#: Execution reached a terminal state, but the nodes bound to ``output`` produced no file with ``type == "output"``.
OUTPUT_MISSING = "comfyui_output_missing"

#: The artifact exists, but its extension is not the kind this endpoint's ``media_type`` should have.
OUTPUT_TYPE_MISMATCH = "comfyui_output_type_mismatch"

#: The artifact's extension matches, but the file header of the bytes on disk is not a container of this ``media_type``.
OUTPUT_CONTAINER_MISMATCH = "comfyui_output_container_mismatch"

#: The cascade from image-reading nodes to delete for reference images or first/end frames reached the artifact node (construction time, see ``request_builder``).
IMAGE_DROP_UNSUPPORTED = "comfyui_image_drop_unsupported"


class ComfyuiError(RuntimeError):
    """ComfyUI channel failure, carrying a persistable, localizable stable failure code.

    Same shape as the declarative runtime's ``DeclarativeRuntimeError`` (``code`` + ``params``), so encoding and rendering of
    failure reasons need no separate path for ComfyUI.
    """

    def __init__(self, code: str, **params: Any) -> None:
        self.code = code
        self.params: dict[str, Any] = params
        super().__init__(code)
