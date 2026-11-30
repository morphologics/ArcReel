"""Inference API for ComfyUI node bindings.

Which node in a workflow takes the prompt and which produces the output is not declared by ComfyUI itself and can
only be inferred externally. Inference runs entirely on the server and only produces **candidates**: each candidate
carries a score and an explanation of matched signals, the frontend renders them, and nothing is saved until the
user confirms (``docs/adr/0082``). Inference and re-import rematching are the same API: the rematch input is just
"this workflow plus its existing node bindings", differing from the first import only in whether the existing
bindings are empty.

The request body has the same shape as the import entry: a body with ``kind`` is accepted as an endpoint definition,
anything else as a raw ComfyUI API workflow, wrapped into a definition by ``media_type``. The admission bar only
goes to the structural level: when re-importing a modified workflow, most nodes that existing entries point to no
longer exist, which is exactly the input rematching has to handle.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body
from pydantic import BaseModel

from arcreel_market_core.comfyui.validator import structural_diagnostics
from lib.custom_provider.comfyui.import_shapes import ImportShape, route_import_payload, ui_workflow_refusal
from lib.custom_provider.comfyui.inference import infer_bindings
from lib.infra.api_errors import UnprocessableError
from server.i18n import Translator

router = APIRouter(prefix="/comfyui", tags=["Custom Endpoints"])

#: The request body is the payload as-is, same shape as the import entry; not declared as ``dict`` so that non-object
#: input also gets structured diagnostics.
InferBody = Annotated[Any, Body()]

ImportMediaType = Literal["image", "video"]


class SignalPayload(BaseModel):
    """一条命中的信号：稳定名、它贡献的分量、给用户看的说明。"""

    signal: str
    weight: int
    message: str


class NotePayload(BaseModel):
    """一条提示。不拦保存，但有它用户才知道某个形态会怎么表现。"""

    code: str
    message: str


class CandidatePayload(BaseModel):
    """一条候选：可直接写进 ``bindings`` 的条目，加上它凭什么被选中。"""

    target: dict[str, Any]
    score: int
    signals: list[SignalPayload]
    selected: bool
    origin: str
    # Length of the upstream chain of the output candidate, used to explain "why this one"; other semantic keys are
    # null.
    depth: int | None = None


class KeyInferencePayload(BaseModel):
    """一个语义键的推断结果。"""

    state: str
    candidates: list[CandidatePayload]
    notes: list[NotePayload]


class InferResponse(BaseModel):
    media_type: str
    # Whether saving this result directly would pass validation: not if any key is ambiguous or pending confirmation,
    # or the prompt or output has no assignment.
    savable: bool
    bindings: dict[str, KeyInferencePayload]
    notes: list[NotePayload]
    import_shape: ImportShape
    # The wrapping result of a raw API workflow; null when the payload was already a definition, and the client keeps
    # using the one it has.
    wrapped_definition: dict[str, Any] | None = None


@router.post("/infer")
async def infer_endpoint_bindings(
    body: InferBody,
    _t: Translator,
    media_type: ImportMediaType = "video",
) -> InferResponse:
    """推断一份 workflow 的节点绑定候选；带既有节点绑定时同时做重导入重匹配。

    服务端不留状态：结果不入库，客户端拿它渲染绑定编辑器，用户确认后经端点的创建或整份替换接口
    保存。``media_type`` 只在载荷是原始 workflow 时生效——端点定义自己带着这一项。
    """
    shape, definition = route_import_payload(body, media_type=media_type)
    if shape is ImportShape.COMFYUI_UI_WORKFLOW:
        raise UnprocessableError("custom_endpoint_definition_invalid").with_diagnostic(
            ui_workflow_refusal().to_payload(_t)
        )
    diagnostics = structural_diagnostics(definition)
    if diagnostics.errors or not isinstance(definition, dict):
        raise UnprocessableError("custom_endpoint_definition_invalid").with_diagnostic(diagnostics.to_payload(_t))
    payload = infer_bindings(definition).to_payload(_t)
    return InferResponse(
        **payload,
        import_shape=shape,
        wrapped_definition=definition if shape is ImportShape.COMFYUI_API_WORKFLOW else None,
    )
