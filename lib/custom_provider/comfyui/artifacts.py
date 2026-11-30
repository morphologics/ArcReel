"""Terminal-state judgement and artifact picking for one execution: both media channels read this one.

A ComfyUI history entry does not say "this succeeded": it lays out every node's outputs alongside a series of execution
events; success or failure must be read from the last event, the final output from the node the ``output`` binding points
to, and "is the output an image or a video" is only reliably told by the file extension (``VHS_VideoCombine`` can also
export animated webp; node type isn't enough to tell).

An extension is just a string in history and says nothing about the container of the bytes on disk, so this module gives a
separate file-header criterion (:func:`container_matches`), checked by the execution layer after writing to disk.

Judgement and picking are pure functions living in the subpackage: they only know the shape of history and the binding
table, unrelated to the backend layer's request / result types. The extension whitelist is kept in one table keyed by
``media_type`` rather than one per channel: two tables would mean two understandings of "what this endpoint should
produce", and an extension one side lets through would be judged a type mismatch by the other.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from arcreel_market_core.comfyui.bindings import targets_of
from lib.backends.container_sniff import sniff_container

from .failures import EXECUTION_ERROR, INTERRUPTED, ComfyuiError

#: ``media_type`` → extensions allowed for artifacts of that media type.
#:
#: The image side deliberately excludes ``.gif`` / ``.apng``: both are animations, and an image endpoint producing them means
#: the artifact binding points to the wrong node (most likely a video combine node); storing it as a storyboard image would
#: give an image with only the first frame. The video side excludes them too: animations are not final video containers.
#:
#: The three video extensions all belong to the ISO BMFF container family, the same rules as the three accepted for reference
#: video uploads (see ``server.services.currency.upload_finalize.UPLOAD_VIDEO_EXTENSIONS``): the final video lands on the
#: canonical ``.mp4`` path of ``lib.project.resource_paths`` with bytes moved as is, so only containers that fit that name are
#: accepted. ``.webm`` is not among them: with its bytes under a ``.mp4`` name, both the extension and the served MIME would lie.
#:
#:
ARTIFACT_SUFFIXES_BY_MEDIA_TYPE: Mapping[str, frozenset[str]] = {
    "image": frozenset({".png", ".jpg", ".jpeg", ".webp"}),
    "video": frozenset({".mp4", ".mov", ".m4v"}),
}

#: ``media_type`` → container MIMEs allowed for artifacts of that media type, matching the extensions in the table above one to one:
#: the three video extensions all belong to ISO BMFF (all sniffed as ``video/mp4``), so video has only one item.
ARTIFACT_CONTAINERS_BY_MEDIA_TYPE: Mapping[str, frozenset[str]] = {
    "image": frozenset({"image/png", "image/jpeg", "image/webp"}),
    "video": frozenset({"video/mp4"}),
}

#: The three keys in a history entry that may hold artifacts. Only these three are read, and only for the node the ``output`` binding points to.
_ARTIFACT_KEYS = ("images", "gifs", "audio")

_EXECUTION_ERROR_EVENT = "execution_error"
_EXECUTION_INTERRUPTED_EVENT = "execution_interrupted"

#: Placeholder value of ``node`` in ``comfyui_execution_error`` when the failing node can't be identified.
_UNKNOWN_NODE = "-"


def output_nodes_of(definition: Mapping[str, Any]) -> list[str]:
    """Node ids the ``output`` binding points to, in binding order."""
    return [str(target["node"]) for target in targets_of((definition.get("bindings") or {}).get("output"))]


def output_artifacts(entry: Mapping[str, Any], output_nodes: Sequence[str]) -> list[Mapping[str, Any]]:
    """Files produced this time by nodes bound to ``output``, in binding order, and per node in the order of the three keys.

    Only the bound nodes are read: side branches in a workflow like ``PreviewImage`` also write artifacts to history, and
    scanning the whole graph would take a preview image as the final output. Entries with ``type != "output"`` are always
    skipped: ``temp`` is an intermediate preview the server may clean up at any time.
    """
    outputs = entry.get("outputs")
    if not isinstance(outputs, Mapping):
        return []
    found: list[Mapping[str, Any]] = []
    for node_id in output_nodes:
        node = outputs.get(node_id)
        if not isinstance(node, Mapping):
            continue
        for key in _ARTIFACT_KEYS:
            items = node.get(key)
            if not isinstance(items, list):
                continue
            found.extend(
                item for item in items if isinstance(item, Mapping) and str(item.get("type") or "") == "output"
            )
    return found


def pick_artifact(artifacts: Sequence[Mapping[str, Any]], media_type: str) -> Mapping[str, Any] | None:
    """The first file in this batch of artifacts that belongs to ``media_type``; ``None`` if none.

    Picked by extension rather than taking the first: a bound node can write to both ``images`` and ``gifs`` (thumbnail plus
    final output), and the order :func:`output_artifacts` gives is ``_ARTIFACT_KEYS``'s own order, unrelated to "which is the final output".

    Extensions outside the whitelist never count as a hit, nor does an unregistered ``media_type``: in those two cases the
    caller reports ``comfyui_output_type_mismatch``, telling the user "the binding points to the wrong node", rather than
    taking a file that shouldn't be stored as this version's artifact.
    """
    allowed = ARTIFACT_SUFFIXES_BY_MEDIA_TYPE.get(media_type, frozenset())
    return next((item for item in artifacts if Path(filename_of(item)).suffix.lower() in allowed), None)


def expected_suffixes_text(media_type: str) -> str:
    """Extensions allowed for ``media_type``, joined into the list part of the failure message; empty string for unregistered media types.

    The read side computes it on the fly from the stored ``media_type`` when rendering ``comfyui_output_type_mismatch``, so
    the whitelist is not part of the stored params: the list is a projection of a static table, not a fact of this failure,
    and storing a copy would only let history records and the table disagree.
    """
    return " / ".join(sorted(ARTIFACT_SUFFIXES_BY_MEDIA_TYPE.get(media_type, frozenset())))


def filename_of(artifact: Mapping[str, Any]) -> str:
    """File name of an artifact entry; empty string when missing (both the extension check and the failure message tolerate it)."""
    return str(artifact.get("filename") or "")


def container_matches(head: bytes, media_type: str) -> bool:
    """Whether this file header is the container ``media_type`` should have; never for an unregistered ``media_type``.

    The extension whitelist only governs the string in history, and a save node can perfectly well write webm bytes under a
    ``.mp4`` name. The bytes on disk are ultimately served with a MIME declared by extension, so the container must be checked again by file header.

    Magic numbers are not recognized here (:func:`lib.backends.container_sniff.sniff_container`); this function only says
    "whether the recognized container counts as what this kind should produce": the three video extensions all belong to ISO
    BMFF, so ``video/webm`` is not in the video allowed set.
    """
    return sniff_container(head) in ARTIFACT_CONTAINERS_BY_MEDIA_TYPE.get(media_type, frozenset())


def terminal_failure(entry: Mapping[str, Any]) -> ComfyuiError | None:
    """Whether a terminal record says success or failure: a failure code for failure, ``None`` for success.

    The criterion is the **last event** of ``status.messages`` rather than ``status_str`` / ``completed``: within one execution
    it is normal for an earlier node to error while later nodes still run to completion; judging by "did an error ever occur"
    would misjudge a finished output as failure, and ``completed`` is also true for an interrupted execution.

    When ``status`` is null (the shape of some versions and proxies) there is nothing to judge by: this case goes by outputs:
    if there is output, treat it as having finished; with no output at all fall back to execution failure, otherwise the
    execution would go all the way to "the artifact node produced nothing", calling an environment problem a misconfigured binding.
    """
    status = entry.get("status")
    if not isinstance(status, Mapping):
        if _has_outputs(entry):
            return None
        return ComfyuiError(
            EXECUTION_ERROR,
            node=_UNKNOWN_NODE,
            detail="ComfyUI reported no execution status and no outputs",
        )
    event, data = _last_message(status)
    if event == _EXECUTION_ERROR_EVENT:
        return ComfyuiError(EXECUTION_ERROR, node=_error_node(data), detail=_error_detail(data))
    if event == _EXECUTION_INTERRUPTED_EVENT:
        return ComfyuiError(INTERRUPTED)
    return None


def history_digest(entry: Mapping[str, Any], output_nodes: Sequence[str]) -> dict[str, Any]:
    """History digest for tracing: keeps only the status and the ``output`` node section.

    The whole history carries every node's full outputs, and a single trace could swell the diagnostic column to hundreds of
    KB, while troubleshooting only needs these two parts.
    """
    outputs = entry.get("outputs")
    kept = (
        {node_id: outputs[node_id] for node_id in output_nodes if node_id in outputs}
        if isinstance(outputs, Mapping)
        else {}
    )
    return {"status": entry.get("status"), "outputs": kept}


def _last_message(status: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    """The last event of ``status.messages``, shaped ``[event name, data]``; the event name is an empty string when there are no messages."""
    messages = status.get("messages")
    if not isinstance(messages, list) or not messages:
        return "", {}
    last = messages[-1]
    if not isinstance(last, list) or not last:
        return "", {}
    data = last[1] if len(last) > 1 and isinstance(last[1], Mapping) else {}
    return str(last[0] or ""), data


def _error_node(data: Mapping[str, Any]) -> str:
    """The failing node's name as the user knows it: ``node_type`` is the node type on the canvas; falls back to the node id when unrecognized."""
    return str(data.get("node_type") or data.get("node_id") or _UNKNOWN_NODE)


def _error_detail(data: Mapping[str, Any]) -> str:
    """The exception summary takes only the message and type lines, no traceback: that runs to hundreds of lines, and the failure reason is stored in full."""
    message = str(data.get("exception_message") or "").strip()
    exception_type = str(data.get("exception_type") or "").strip()
    if message and exception_type:
        return f"{exception_type}: {message}"
    return message or exception_type or "node raised an exception"


def _has_outputs(entry: Mapping[str, Any]) -> bool:
    outputs = entry.get("outputs")
    return isinstance(outputs, Mapping) and bool(outputs)
