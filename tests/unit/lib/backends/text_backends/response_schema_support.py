"""All structured-output models sent to text models as ``response_schema``, for parametrizing the schema content cases.

When adding a structured-output call site, add its model to :func:`response_schema_models` so the schema content constraints cover it.
"""

from typing import get_args

import pytest
from pydantic import BaseModel


def response_schema_models() -> list[type[BaseModel]]:
    """The response_schema actually passed at each call site; dynamic models are built once each for a multi-value and a single-value duration enum."""
    from lib.episode.episode_planner import DramaPlanDraft, NarrationPlanDraft
    from lib.project.project_manager import ProjectOverview
    from lib.script.script_models import (
        AdReferenceFlatScript,
        AdVisualScript,
        DramaVisualScript,
        NarrationVisualEpisodeScript,
        ReferenceAuthoringResponse,
        ReferencePromptAuthoringFlatScript,
        build_drama_script_plan_model,
        build_episode_script_model,
        build_narration_script_plan_model,
        build_reference_units_script_plan_model,
        with_new_assets_field,
    )

    models: list[type[BaseModel]] = [
        NarrationPlanDraft,
        DramaPlanDraft,
        ReferenceAuthoringResponse,
        ReferencePromptAuthoringFlatScript,
        NarrationVisualEpisodeScript,
        DramaVisualScript,
        AdVisualScript,
        AdReferenceFlatScript,
        ProjectOverview,
    ]
    for durations in ([4, 6, 8], [8]):
        models += [
            build_drama_script_plan_model(durations),
            build_narration_script_plan_model(durations),
            build_reference_units_script_plan_model(durations),
            with_new_assets_field(build_episode_script_model("ad", durations)),
        ]
    return models


def response_schema_params() -> list:
    """pytest param form of :func:`response_schema_models`; dynamic models share a name, so ids carry an index to tell them apart."""
    return [pytest.param(model, id=f"{i}-{model.__name__}") for i, model in enumerate(response_schema_models())]


def _model_field_descriptions(model: type[BaseModel]) -> set[str]:
    """All field ``description`` values on the model and its nested models."""
    seen: set[type[BaseModel]] = set()
    found: set[str] = set()

    def visit(tp: object) -> None:
        if isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in seen:
            seen.add(tp)
            for field in tp.model_fields.values():
                if field.description:
                    found.add(field.description)
                visit(field.annotation)
        for arg in get_args(tp):
            visit(arg)

    visit(model)
    return found


def class_docstring_texts(model: type[BaseModel]) -> set[str]:
    """``model`` 的默认 schema 里由类 docstring 生成的说明，即发给模型的内容不应带的文本。

    取顶层与各 ``$defs`` 定义上的 ``description``。与字段说明同文的除外（如 ``Composition`` 的「构图信息」）：
    默认 schema 在这种情况下只把它留在定义上，无法与字段说明区分，故从模型类上取字段说明排除掉。
    """
    raw = model.model_json_schema()
    nodes = [raw, *raw.get("$defs", {}).values()]
    return {node["description"] for node in nodes if "description" in node} - _model_field_descriptions(model)
