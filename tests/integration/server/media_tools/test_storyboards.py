"""``ToolOutcome`` of the generate_storyboards handler."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from lib.infra.async_thread import run_sync_transaction
from tests.integration.server.agent_tool_support import (
    ToolHarness,
    activate_unbound_project,
    read_generation_result,
    run_declared_tool,
)


async def _succeed_every_spec(*, specs, **_batch_kwargs):
    from lib.generation.generation_queue_client import BatchTaskResult

    return [
        BatchTaskResult(
            resource_id=spec.resource_id,
            task_id="t1",
            status="succeeded",
            result={"file_path": f"storyboards/scene_{spec.resource_id}.png"},
        )
        for spec in specs
    ], []


async def test_generate_storyboards_happy(fake_ctx: ToolHarness) -> None:
    captured: list[Any] = []

    async def fake_batch(*, specs, **batch_kwargs):
        captured.extend(specs)
        return await _succeed_every_spec(specs=specs, **batch_kwargs)

    # Strip storyboard_image to force selection
    fake_ctx.pm.script_payload["segments"][0]["generated_assets"] = {}
    semantic_prompt = {
        "scene": "村口黄昏",
        "composition": {"shot_type": "Medium Shot", "lighting": "暖光", "ambiance": "薄雾"},
    }
    fake_ctx.pm.script_payload["segments"][0]["image_prompt"] = semantic_prompt

    out = await run_declared_tool(
        "generate_storyboards", fake_ctx, {"script": "episode_1.json"}, batch_waiter=fake_batch
    )

    assert read_generation_result(out).succeeded == ["E1S01"]
    assert captured[0].payload["prompt"] == semantic_prompt


@pytest.mark.parametrize(
    "previous_state",
    ["active", "chapter-break", "finished-during-probe", "finished-during-probe-missing-only", "already-available"],
)
async def test_generate_storyboards_previous_outside_requested_ids(
    idle_fake_ctx: ToolHarness,
    concurrent_session_factory,
    configure_storyboard_image_model,
    monkeypatch,
    previous_state,
) -> None:
    ctx = idle_fake_ctx
    model_key, model_id = await configure_storyboard_image_model(concurrent_session_factory, limit=4)
    ctx.pm.project_payload["image_provider_i2i"] = model_key
    first = ctx.pm.script_payload["segments"][0]
    previous_assets = first["generated_assets"]
    if previous_state != "already-available":
        (ctx.project_path / previous_assets["storyboard_image"]).unlink()
        first["generated_assets"] = {}
    ctx.pm.script_payload["segments"].append(
        dict(
            first,
            segment_id="E1S02",
            generated_assets={},
            products_in_shot=["保温杯"],
            segment_break=previous_state == "chapter-break",
        )
    )
    originals = [f"products/refs/cup_{n}.jpg" for n in range(3 if previous_state == "already-available" else 4)]
    ctx.pm.project_payload["products"]["保温杯"]["reference_images"] = originals
    (ctx.project_path / "products" / "refs").mkdir(parents=True)
    for path in originals:
        (ctx.project_path / path).write_bytes(b"reference")
    previous = None
    if previous_state != "already-available":
        previous = await ctx.queue.enqueue_task(
            project_name=ctx.project_name,
            task_type="storyboard",
            media_type="image",
            resource_id="E1S01",
            script_file="episode_1.json",
            payload={"prompt": first["image_prompt"]},
            source="webui",
            user_id=ctx.caller.user_id,
        )

    if previous_state.startswith("finished-during-probe"):
        assert previous is not None
        task_id = previous["task_id"]
        original_load = ctx.pm.load_script
        original_probe = ctx.queue.get_active_tasks_for_resources
        assert await ctx.queue.claim_next_task("image")

        def commit_previous():
            first["generated_assets"] = previous_assets
            (ctx.project_path / previous_assets["storyboard_image"]).write_bytes(b"storyboard")
            ctx.pm.mirror_to_disk()

        async def probe(**kwargs):
            await run_sync_transaction(commit_previous)
            assert await ctx.queue.mark_task_succeeded(task_id, {"file_path": previous_assets["storyboard_image"]})
            return await original_probe(**kwargs)

        monkeypatch.setattr(ctx.pm, "load_script", lambda *args: deepcopy(original_load(*args)))
        monkeypatch.setattr(ctx.queue, "get_active_tasks_for_resources", probe)

    submitted = []

    async def capture_batch(*, specs, **kwargs):
        submitted.extend(spec.resource_id for spec in specs)
        return await _succeed_every_spec(specs=specs, **kwargs)

    arguments: dict[str, Any] = {"script": "episode_1.json"}
    if previous_state != "finished-during-probe-missing-only":
        arguments["segment_ids"] = ["E1S02"]
    out = await run_declared_tool(
        "generate_storyboards",
        ctx,
        arguments,
        batch_waiter=capture_batch,
    )

    result = read_generation_result(out)
    if previous_state in {"chapter-break", "already-available"}:
        assert result.succeeded == submitted == ["E1S02"]
        return
    assert result.blocked == ["E1S02"]
    problem = result.items[0].problem
    assert problem is not None
    assert problem.code == "image_reference_images_exceeded"
    assert problem.params == {
        "model": model_id,
        "limit": 4,
        "count": 5,
        "names": "E1S01",
        "previous_storyboard": "E1S01",
    }
    if previous_state == "finished-during-probe-missing-only":
        assert [item.unit_id for item in result.skipped] == ["E1S01"]
    assert submitted == []


async def test_generate_storyboards_rejects_unbound_active_script_before_enqueue(fake_ctx: ToolHarness) -> None:
    activate_unbound_project(fake_ctx)
    fake_ctx.pm.script_payload["segments"][0]["generated_assets"] = {}

    async def unreachable_batch(**_batch_kwargs):
        raise AssertionError("未绑定的剧本不该走到入队")

    out = await run_declared_tool(
        "generate_storyboards", fake_ctx, {"script": "episode_1.json"}, batch_waiter=unreachable_batch
    )

    assert out.problem is not None
    assert "not bound" in out.problem.detail


async def test_generate_storyboards_selects_item_with_corrupt_generated_assets(fake_ctx: ToolHarness) -> None:
    """When generated_assets is non-dict dirty data (e.g. a string) treat it as missing; do not raise AttributeError."""
    fake_ctx.pm.script_payload["segments"][0]["generated_assets"] = "corrupt"

    out = await run_declared_tool(
        "generate_storyboards", fake_ctx, {"script": "episode_1.json"}, batch_waiter=_succeed_every_spec
    )

    assert read_generation_result(out).succeeded == ["E1S01"]


async def test_generate_storyboards_blocks_an_unregistered_reference(fake_ctx: ToolHarness) -> None:
    """The agent entry judges the same as Web submission: an unregistered reference blocks this shot; no task is created,
    nothing is billed.
    """

    async def unreachable_batch(**_batch_kwargs):
        raise AssertionError("引用有缺口时不该走到入队")

    fake_ctx.pm.script_payload["segments"][0]["characters_in_segment"] = ["无名氏"]
    fake_ctx.pm.script_payload["segments"][0]["generated_assets"] = {}

    out = await run_declared_tool(
        "generate_storyboards", fake_ctx, {"script": "episode_1.json"}, batch_waiter=unreachable_batch
    )

    result = read_generation_result(out)
    assert result.blocked == ["E1S01"]
    problem = next(item for item in result.items if item.unit_id == "E1S01").problem
    assert problem is not None
    assert (problem.code, problem.action) == ("reference_asset_unregistered", "generate_dependency")
    assert problem.params["missing_text"] == "无名氏"


async def test_generate_storyboards_rejects_mismatched_unit_script(fake_ctx: ToolHarness) -> None:
    """A mismatched script must not fall into the fake success "all shots' storyboard images are generated" -- report a
    structural error and guide a re-split.
    """
    fake_ctx.pm.script_payload = {
        "content_mode": "narration",
        "episode": 1,
        "video_units": [{"unit_id": "E1U1"}],
    }

    out = await run_declared_tool("generate_storyboards", fake_ctx, {"script": "episode_1.json"})

    assert out.problem is not None
    assert "骨架" in out.problem.detail
    assert "重新拆分" in out.problem.detail


async def test_generate_storyboards_error(fake_ctx: ToolHarness) -> None:
    def boom(*args, **kwargs):
        raise ValueError("bad script")

    fake_ctx.pm.load_script = boom

    out = await run_declared_tool("generate_storyboards", fake_ctx, {"script": "episode_1.json"})

    assert out.problem is not None
    assert out.problem.code == "internal_error"


async def test_generate_storyboards_rejects_path_in_script_arg(fake_ctx: ToolHarness) -> None:
    """A script name with a path separator passed by the Agent is rejected at request validation."""
    out = await run_declared_tool("generate_storyboards", fake_ctx, {"script": "../etc/passwd"})

    assert out.problem is not None
    assert out.problem.code == "invalid_request"


async def test_generate_storyboards_blocks_only_the_entry_whose_prompt_is_pending(fake_ctx: ToolHarness) -> None:
    """A mechanically converted entry's image_prompt is None: block that shot alone, no billing; other shots are enqueued
    as usual.
    """
    enqueued: list[str] = []

    async def fake_batch(*, specs, **_batch_kwargs):
        enqueued.extend(spec.resource_id for spec in specs)
        return [], []

    fake_ctx.pm.script_payload["segments"][0]["generated_assets"] = {}
    fake_ctx.pm.script_payload["segments"].append(
        {
            "segment_id": "E1S02",
            "image_prompt": None,
            "novel_text": "他停下脚步。",
            "video_prompt": None,
            "duration_seconds": 4,
            "generated_assets": {},
        }
    )

    out = await run_declared_tool(
        "generate_storyboards", fake_ctx, {"script": "episode_1.json"}, batch_waiter=fake_batch
    )

    result = read_generation_result(out)
    assert result.blocked == ["E1S02"]
    assert enqueued == ["E1S01"]
    problem = next(item for item in result.items if item.unit_id == "E1S02").problem
    assert problem is not None
    assert (problem.code, problem.action) == ("generation_unit_request_invalid", "fix_input")
    assert "E1S02" in problem.detail
