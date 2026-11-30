"""三条脚本规划路线共用的违约条目与报告。"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Protocol

from pydantic import ValidationError


class _EnumValue(Protocol):
    @property
    def value(self) -> str: ...


class _SpeechProblemLocation(Protocol):
    @property
    def path(self) -> Sequence[str | int]: ...

    @property
    def line(self) -> int | None: ...


class _SpeechProblemLike(Protocol):
    @property
    def code(self) -> _EnumValue: ...

    @property
    def reason(self) -> _EnumValue: ...

    @property
    def action(self) -> _EnumValue: ...

    @property
    def locations(self) -> Sequence[_SpeechProblemLocation]: ...


DRAFT_VIOLATION_MESSAGE_PREFIX = "draft_violation_"


def draft_violation_message_key(code: str) -> str:
    """违约 ``code`` 对应的 Web 文案 key。"""
    return f"{DRAFT_VIOLATION_MESSAGE_PREFIX}{code}"


SCHEMA_ERROR_PARAM = "schema_error"


class DraftViolation(ValueError):
    """草稿产出违约。引用语法误用只是其中一类——原文锚、台词量、台词保真与生成侧的补充
    判定同走这个类型。消息含定位与修复出路，供工具错误信封原样回传给 Agent。

    ``code`` 是违约类的机读标识，``label`` 是定位前缀（``unit E1U02`` / ``segment E1S03`` 一类）：
    消息本身面向 Agent、措辞可改，报告的分组与测试的按类断言不该挂在措辞上。两者均可为空——
    异常在校验器外被构造时（如生成侧的补充判定）只有消息。

    ``line`` 是该单元正文内 0-based 的原始行号（``text.splitlines()`` 坐标系，与前端
    ``toScriptLines`` 的 ``sourceLine`` 同一坐标系），仅在校验发生于具体某一行时才有意义
    （如语法误用）；单元级、无自然行归属的违约（台词量超载、引用未登记等）留空，供呈现层
    区分「行内锚定」与「落卡内聚合区」两条路径。

    ``item_index`` 是违约所在条目在草稿正文条目数组（``units`` / ``scenes`` / ``segments``）里的
    0-based 下标，``item_id`` 是该条目的 ID（参考单元 ``unit_id``、分镜 ``segment_id`` 等）；呈现层
    按下标把违约挂到对应条目上，不解析 ``label``。两者都为空即整集层面的违约。

    ``params`` 不为 None 表示 ``code`` 是文案 key，Web 按 code 与参数本地化；
    ``str(violation)`` 始终保留面向 Agent 的原始消息。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        label: str = "",
        line: int | None = None,
        locations: tuple[dict[str, object], ...] = (),
        reason: str | None = None,
        action: str | None = None,
        item_index: int | None = None,
        item_id: str | None = None,
        params: dict[str, object] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.label = label
        self.line = line
        self.locations = locations
        self.reason = reason
        self.action = action
        self.item_index = item_index
        self.item_id = item_id
        self.params = params


def speech_problem_violation(problem: _SpeechProblemLike, *, label: str) -> DraftViolation:
    locations = ", ".join(
        ".".join(str(part) for part in location.path) + (f" line {location.line}" if location.line is not None else "")
        for location in problem.locations
    )
    display_locations = ", ".join(
        ".".join(str(part) for part in location.path) + (f":{location.line + 1}" if location.line is not None else "")
        for location in problem.locations
    )
    line = problem.locations[0].line if len(problem.locations) == 1 else None
    return DraftViolation(
        f"{label} failed the speech admission check ({problem.reason.value}, at: {locations}); next step: {problem.action.value}",
        code=problem.code.value,
        label=label,
        line=line,
        locations=tuple({"path": list(location.path), "line": location.line} for location in problem.locations),
        reason=problem.reason.value,
        action=problem.action.value,
        params={"label": label, "location": display_locations},
    )


def schema_violations(
    exc: ValidationError, content: dict[str, Any], root: str, id_field: str | None = None
) -> list[DraftViolation]:
    """Locate schema field errors by their original entry; top-level or whole-array errors stay as episode-level violations."""
    items = content.get(root)
    violations: list[DraftViolation] = []
    for error in exc.errors():
        loc = error["loc"]
        index = loc[1] if len(loc) > 1 and loc[0] == root and type(loc[1]) is int else None
        item = items[index] if isinstance(items, list) and index is not None and index < len(items) else None
        item_id = item.get(id_field) if isinstance(item, dict) and id_field is not None else None
        value = error.get("input")
        show_value = error["type"] != "missing" and isinstance(value, (bool, int, float, str)) and len(str(value)) <= 40
        shown = f" (current value: {json.dumps(value, ensure_ascii=False)})" if show_value else ""
        schema_error: dict[str, object] = {"type": error["type"], "msg": error["msg"]}
        ctx = {key: item for key, item in (error.get("ctx") or {}).items() if isinstance(item, (bool, int, float, str))}
        if ctx:
            schema_error["ctx"] = ctx
        if show_value:
            schema_error["input"] = value
        violations.append(
            DraftViolation(
                f"Draft field content.{'.'.join(str(part) for part in loc)} does not match the output structure: {error['msg']}{shown}",
                code="schema_invalid",
                item_index=index,
                item_id=item_id if isinstance(item_id, str) else None,
                params={
                    "path": "content." + ".".join(str(part) for part in loc),
                    "detail": error["type"] + (f" ({json.dumps(value, ensure_ascii=False)})" if shown else ""),
                    SCHEMA_ERROR_PARAM: schema_error,
                },
            )
        )
    return violations


class DraftViolations(DraftViolation):
    """Multiple violations collected in one validation pass. The message is the per-item report; ``items`` keeps the structured entries.

    Inherits :class:`DraftViolation` instead of a separate type: existing callers catch and assert on ``DraftViolation``, and only
    if the aggregate takes the same branch do "one" and "many" not fork into two handling paths.
    """

    def __init__(self, items: Sequence[DraftViolation]):
        super().__init__(render_violation_report(items), code="multiple", label="")
        self.items: list[DraftViolation] = list(items)


def violation_items(exc: DraftViolation) -> list[DraftViolation]:
    """把单条或聚合的违约一律摊平成条目列表。"""
    return list(exc.items) if isinstance(exc, DraftViolations) else [exc]


def collect_violations(
    checks: Iterable[Callable[[], Any]], *, item_index: int | None = None, item_id: str | None = None
) -> list[DraftViolation]:
    """Run each check in turn, collecting :class:`DraftViolation` instead of stopping at the first violation.

    A single check function still raises at its first violation (the checks share one traversal and later checks depend on earlier
    conclusions), so one call contributes at most one; passing each unit's check entry points separately lets the report cover all
    units instead of stopping at the first bad one -- the Agent sees everything to fix in one round.

    Only ``DraftViolation`` is swallowed: other exceptions (parser internal errors, type errors from dirty data) propagate as usual
    and are not disguised as a content violation.

    When ``item_index`` / ``item_id`` are given, the violations collected by this batch of checks are located to that entry (ones
    that already carry a location are left alone).
    """
    found: list[DraftViolation] = []
    for check in checks:
        try:
            check()
        except DraftViolation as exc:
            found.extend(violation_items(exc))
    if item_index is not None or item_id is not None:
        locate_violations(found, item_index=item_index, item_id=item_id)
    return found


def locate_violations(
    violations: Iterable[DraftViolation], *, item_index: int | None = None, item_id: str | None = None
) -> None:
    """Add entry locations to violations not yet located; those already located keep their values."""
    for violation in violations:
        if violation.item_index is None and item_index is not None:
            violation.item_index = item_index
        if violation.item_id is None and item_id is not None:
            violation.item_id = item_id


def locate_violations_by_id(violations: Iterable[DraftViolation], item_ids: Sequence[str]) -> None:
    """Fill in ``item_index`` from the position of ``item_id`` in the entry ID sequence."""
    positions = {item_id: index for index, item_id in enumerate(item_ids)}
    for violation in violations:
        if violation.item_index is None and violation.item_id in positions:
            violation.item_index = positions[violation.item_id]


def violation_entries(violations: Sequence[DraftViolation]) -> list[dict[str, Any]]:
    """违约异常 → 落盘 / 呈现用的结构化条目（违约类 + 定位前缀 + 消息 + 可选行号与条目定位）。"""
    entries: list[dict[str, Any]] = []
    for violation in violations:
        entry: dict[str, Any] = {
            "code": violation.code,
            "label": violation.label,
            "message": str(violation),
            "line": violation.line,
        }
        if violation.locations:
            entry["locations"] = list(violation.locations)
        if violation.reason is not None:
            entry["reason"] = violation.reason
        if violation.action is not None:
            entry["action"] = violation.action
        if violation.item_index is not None:
            entry["item_index"] = violation.item_index
        if violation.item_id is not None:
            entry["item_id"] = violation.item_id
        if violation.params is not None:
            entry["params"] = violation.params
        entries.append(entry)
    return entries


def render_violation_report(violations: Sequence[DraftViolation]) -> str:
    """Render violation entries as a numbered report text (one per line, with the violation class tagged)."""
    lines: list[str] = []
    for index, violation in enumerate(violations, start=1):
        suffix = f"[{violation.code}] " if violation.code else ""
        lines.append(f"{index}. {suffix}{violation}")
    return "\n".join(lines)


__all__ = [
    "DRAFT_VIOLATION_MESSAGE_PREFIX",
    "SCHEMA_ERROR_PARAM",
    "DraftViolation",
    "DraftViolations",
    "collect_violations",
    "draft_violation_message_key",
    "locate_violations",
    "locate_violations_by_id",
    "render_violation_report",
    "violation_entries",
    "violation_items",
]
