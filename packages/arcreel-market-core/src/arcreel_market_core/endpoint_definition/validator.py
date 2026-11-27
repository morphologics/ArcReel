"""Shared validator for endpoint definitions: the single decision implementation used by save, the validate API, endpoint tests and import.

The entry point :func:`validate_definition` first runs the container layer (is an object, has `kind`, `kind` has a
validator), then dispatches by `kind`. A kind outside the registry is rejected in a structured way at the container
layer, so it never enters one kind's rules and produces a pile of secondary errors unrelated to the real problem.

A declarative kind passes only when both gates pass: `schema.json` governs structure (field set, types, enums), and
this module governs semantics. Placeholders may only reference declared variables, credentials are written only from
the `auth` section, capability declarations and the assets actually referenced agree in both directions, and every
value path falls within the restricted JSONPath subset. The output of both layers is unified into
:class:`DefinitionIssue`, so consumers always see the same set of codes.

Pure logic: no database access, no requests, no environment reads. The input is one already-parsed JSON value.

端点定义的共享校验器：保存、validate 接口、端点测试与 import 期唯一的判定实现。

入口 :func:`validate_definition` 先过容器层（是对象、有 ``kind``、``kind`` 有校验实现），再按
``kind`` 分派——名录外的 kind 在容器层就被结构化拒绝，不会走进某一种 kind 的规则里报出一串与
真正问题无关的次生错误。

声明式 kind 的两层闸门合起来才算通过：``schema.json`` 管结构（字段集、类型、枚举），本模块管
语义——占位符只能引用声明过的变量、凭证只从 ``auth`` 节写入、能力声明与实际引用的素材两向一致、
每条取值路径落在 JSONPath 受限子集内。两层的产出统一成 :class:`DefinitionIssue`，消费方拿到的
永远是同一套码。

纯逻辑：不碰数据库、不发请求、不读环境，输入是一份已解析的 JSON 值。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, fields
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from jsonschema import Draft202012Validator

from arcreel_market_core.auth_section import (
    check_auth_section,
    duplicate_header_issues,
    malformed_placeholders,
    placeholder_names,
)
from arcreel_market_core.comfyui.validator import (
    CURRENT_SCHEMA_VERSION as COMFYUI_SCHEMA_VERSION,
)
from arcreel_market_core.comfyui.validator import (
    validate_comfyui_definition,
)
from arcreel_market_core.definition_diagnostics import (
    DefinitionDiagnostics,
    DefinitionErrorCode,
    DefinitionIssue,
    join_path,
)
from arcreel_market_core.definition_schema_errors import most_specific, translate_schema_error
from arcreel_market_core.video_backend_contract import (
    ProviderJobStatus,
    ReferenceAudioMode,
    VideoCapabilities,
    audio_capability_pair_is_coherent,
)

from .jsonpath_subset import JsonPathSubsetError, parse_json_path
from .kinds import COMFYUI_KIND, DECLARATIVE_KIND
from .media_type import definition_media_type
from .template_engine import enum_map_key

SCHEMA_PATH = Path(__file__).parent / "schema.json"

# Version of the definition format itself; on write the `schema_version` in the file is not rewritten, and the validator does no definition migration.
#: 定义格式自身的版本；写入时不改写文件里的 ``schema_version``，校验器也不做定义迁移。
CURRENT_SCHEMA_VERSION = "1.2.0"

# Reserved variables always available in a video definition's request template. `width` / `height` are derived from aspect ratio and resolution and accept no parameters.
#: 视频定义请求模板里随时可用的保留变量。``width`` / ``height`` 由比例与分辨率派生，不接受参数。
BASE_VARIABLES = frozenset(
    {
        "base_url",
        "model",
        "prompt",
        "duration",
        "aspect_ratio",
        "resolution",
        "generate_audio",
        "seed",
        "width",
        "height",
        "task_uuid",  # fresh UUID per request (template_engine.build_context)
        "width_64",  # width/height rounded to multiples of 64, max 2048 (build_context)
        "height_64",
    }
)

# Variables in a video definition that may only be enum-mapped: these tier parameters are what the provider renames; renaming prompt and the like is meaningless.
#: 视频定义里只能做枚举映射的变量：供应商侧改名的都是这几个档位参数，prompt 之类改名没有意义。
ENUM_MAP_VARIABLES = frozenset({"duration", "aspect_ratio", "resolution", "generate_audio"})

# Variables in a video definition that may declare defaults, with their host types: the tier
# parameters the caller may omit. base_url / model / prompt are sent on every call, and width /
# height are derived from aspect ratio and resolution, so declaring defaults for them would only
# mask a truly missing argument. The type is the ArcReel-side parameter type: the default enters the
# context unchanged before rendering, and a wrongly typed aspect_ratio / resolution would leave the
# width/height derivation without a tier (a definition referencing {{ width }} would fail to render
# on every call that omits the parameter), while a wrongly typed duration / generate_audio would
# skew the native-type semantics of whole-value placeholders.
#: 视频定义里可声明缺省值的变量与各自的宿主类型：调用方可以不填的那几个档位参数。base_url /
#: model / prompt 每次调用都带，width / height 由比例与分辨率派生，给它们声明缺省值只会掩盖
#: 真正的缺参。类型即 ArcReel 侧参数类型——缺省值渲染前原样进上下文，错型的 aspect_ratio /
#: resolution 会让宽高派生拿不到档位（引用 {{ width }} 的定义每次未指定参数都渲染失败），
#: 错型的 duration / generate_audio 则把整值占位符保留原生类型的语义带歪。
DEFAULT_VALUE_TYPES: dict[str, type] = {
    "duration": int,
    "aspect_ratio": str,
    "resolution": str,
    "generate_audio": bool,
    "seed": int,
}

# Capability fields of a video definition, with the same names and meaning as `VideoCapabilities`.
#: 视频定义的能力字段，与 ``VideoCapabilities`` 同名同义。
VIDEO_CAPABILITY_FIELDS = frozenset(field.name for field in fields(VideoCapabilities))


@dataclass(frozen=True)
class MediaTypeRules:
    """The set of fields available to a definition of one media type.

        `schema.json` holds the union across media types; this table narrows it by the `media_type` the definition
        declares. Writing a field that only another media type has reports `media_type_field_not_allowed` rather than
        a generic unknown field or undeclared variable, so the author sees the error is about the media type.

    一种媒体类型的定义可用的字段集合。

    ``schema.json`` 收各媒体类型的并集，本表按定义声明的 ``media_type`` 收窄：写了另一种媒体
    类型才有的字段，报 ``media_type_field_not_allowed`` 而不是笼统的未知字段或未声明变量，
    写定义的人才知道错在媒体类型上。
    """

    #: Reserved variables the request template may reference. / 请求模板可引用的保留变量。
    variables: frozenset[str]
    #: Variables that may be enum-mapped. / 可做枚举映射的变量。
    enum_map_variables: frozenset[str]
    #: Variables that may declare defaults, with their host types. / 可声明缺省值的变量与各自的宿主类型。
    default_value_types: Mapping[str, type]
    #: Asset sources allowed for `inputs.*.source`. / ``inputs.*.source`` 可取的素材来源。
    input_sources: frozenset[str]
    #: Fields the `capabilities` section may contain. / ``capabilities`` 节可写的字段。
    capabilities: frozenset[str]
    # Artifact extraction keys, in the order the runtime uses them. The `extract` of the section that
    # holds the artifact (`poll` when there is no `result` section, otherwise `result`) must contain at
    # least one.
    #: 产物提取键，按运行时取用的先后排列。产物所在节（无 ``result`` 节时为 ``poll``，否则为
    #: ``result``）的 ``extract`` 至少写一项。
    artifact_keys: tuple[str, ...]
    #: Whether `extract` may contain `usage` (billing duration). / ``extract`` 可否写 ``usage``（计费时长）。
    usage_extract: bool
    #: Capabilities of which at least one must be declared true; empty means no requirement. / 至少一项须声明为真的能力；为空表示不要求。
    required_capabilities: tuple[str, ...]


#: `media_type` → the field set of that media type. / ``media_type`` → 该媒体类型的字段集合。
MEDIA_TYPE_RULES: Mapping[str, MediaTypeRules] = {
    "video": MediaTypeRules(
        variables=BASE_VARIABLES,
        enum_map_variables=ENUM_MAP_VARIABLES,
        default_value_types=DEFAULT_VALUE_TYPES,
        input_sources=frozenset({"start_image", "end_image", "reference_images", "reference_audio_files"}),
        capabilities=VIDEO_CAPABILITY_FIELDS,
        artifact_keys=("video_url",),
        usage_extract=True,
        required_capabilities=(),
    ),
    "image": MediaTypeRules(
        variables=frozenset({"base_url", "model", "prompt", "aspect_ratio", "resolution", "seed", "width", "height",
                             "task_uuid", "width_64", "height_64"}),  # see BASE_VARIABLES
        enum_map_variables=frozenset({"aspect_ratio", "resolution"}),
        default_value_types={"aspect_ratio": str, "resolution": str, "seed": int},
        input_sources=frozenset({"reference_images"}),
        capabilities=frozenset({"text_to_image", "image_to_image", "max_reference_images"}),
        artifact_keys=("image_url", "image_b64"),
        usage_extract=False,
        required_capabilities=("text_to_image", "image_to_image"),
    ),
}

# Reserved variables available to any media type: only names outside this set are truly undeclared variables.
#: 任一媒体类型可用的保留变量：不在其中的名字才是真正未声明的变量。
_ALL_VARIABLES = frozenset().union(*(rules.variables for rules in MEDIA_TYPE_RULES.values()))
_ALL_ENUM_MAP_VARIABLES = frozenset().union(*(rules.enum_map_variables for rules in MEDIA_TYPE_RULES.values()))
_ALL_DEFAULTABLE_VARIABLES = frozenset().union(*(rules.default_value_types for rules in MEDIA_TYPE_RULES.values()))
_ALL_ARTIFACT_KEYS = frozenset().union(*(rules.artifact_keys for rules in MEDIA_TYPE_RULES.values()))

# List-type asset sources: they can only be expanded via `$each`; interpolating them directly would stringify the whole list into the request.
#: 列表型素材来源：只能经 ``$each`` 展开，直接内插会把整个列表串化进请求。
LIST_INPUT_SOURCES = frozenset({"reference_images", "reference_audio_files"})

# Image-type asset sources (everything in the `inputs.*.source` enum except reference audio). A
# required image input means the request shape must carry an image, and `capabilities.text_to_video`
# is derived from this set. The validator and the synthesis in
# :mod:`lib.custom_provider.capabilities` share the same set; the two must not keep separate copies,
# because a drifting set would make a declaration accepted at save time yield the opposite
# `text_to_video` at synthesis time.
#: 图片型素材来源（``inputs.*.source`` 枚举中除参考音频外的全部）。声明为必需的图输入意味着该
#: 请求形状必须带图，``capabilities.text_to_video`` 由这份集合推导；校验器与
#: :mod:`lib.custom_provider.capabilities` 的合成共用同一份，两处不得各存一份——集合漂移会让
#: 保存期放行的声明在合成期得出相反的 ``text_to_video``。
IMAGE_INPUT_SOURCES = frozenset({"start_image", "end_image", "reference_images"})


def requires_image_input(inputs: Mapping[str, Any] | None) -> bool:
    """Whether the request shape described by the definition must carry an image: the source `capabilities.text_to_video` is derived from.

        The validator's consistency check, capability synthesis and the spec projection all read this function.
        `text_to_video` is a bit derived from the request shape; an explicit declaration in the definition is only a
        redundant assertion (an inconsistency is reported at save time as `capability_incoherent`). If any consumer
        switched to reading the `capabilities` section directly, a valid definition that does not declare the bit would
        get the opposite conclusion from its request shape.

    该定义描述的请求形状是否必须带图——``capabilities.text_to_video`` 的推导来源。

    校验器的一致性检查、能力合成与 spec 投影三处共读本函数：``text_to_video`` 是从请求形状推导
    出来的位，定义里的显式声明只是一份冗余断言（不一致时保存期即报 ``capability_incoherent``）。
    任一消费方改从 ``capabilities`` 节直接取值，就会对不声明该位的合法定义得出与请求形状相反的
    结论。
    """
    return any(
        isinstance(declaration, Mapping)
        and declaration.get("required") is True
        and declaration.get("source") in IMAGE_INPUT_SOURCES
        for declaration in (inputs or {}).values()
    )


# Status tiers a declarative definition can produce. `expired` is not produced by declarative definitions; expiry semantics map to `failed`.
#: 声明式能产出的状态档位。``expired`` 不由声明式产生，过期语义映射到 ``failed``。
CANONICAL_STATUSES = frozenset(
    {
        ProviderJobStatus.QUEUED.value,
        ProviderJobStatus.RUNNING.value,
        ProviderJobStatus.SUCCEEDED.value,
        ProviderJobStatus.FAILED.value,
    }
)

# Pairing of capability bits and asset sources: the two-way consistency check runs pair by pair, blocking both over-claiming and under-reporting.
#: 能力位与素材来源的配对：两向一致性检查逐对跑，谎报与漏报都拦。
CAPABILITY_SOURCE_PAIRS: tuple[tuple[str, str], ...] = (
    ("first_frame", "start_image"),
    ("last_frame", "end_image"),
    ("max_reference_images", "reference_images"),
    ("reference_audio_mode", "reference_audio_files"),
)

# Field names the format does not accept but definition authors easily write, mapped to where they went: reporting "field removed" on its own is more useful than a generic "unknown field".
#: 格式不接受、但写定义的人容易写出来的字段名 → 其去处：单独报「字段已移除」比笼统的「未知字段」好用。
REMOVED_FIELD_REASONS: Mapping[str, str] = {
    "query": "val_ce_removed_reason_request_query",
    "success_status_codes": "val_ce_removed_reason_status_codes",
    "retry_status_codes": "val_ce_removed_reason_status_codes",
    "expired_status_codes": "val_ce_removed_reason_status_codes",
    "interval_seconds": "val_ce_removed_reason_polling_policy",
    "timeout_seconds": "val_ce_removed_reason_polling_policy",
    "source": "val_ce_removed_reason_extract_source",
    "duration_seconds": "val_ce_removed_reason_extract_usage_keys",
    "mime_types": "val_ce_removed_reason_mime_types",
}


@cache
def load_schema() -> dict[str, Any]:
    """Read and cache `schema.json`. Public, so the docs site, Agent skill and frontend can take the same contract.

    读入并缓存 ``schema.json``。对外公开，供文档站、Agent skill 与前端取同一份契约。
    """
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@cache
def _schema_validator() -> Draft202012Validator:
    schema = load_schema()
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_definition(document: object) -> DefinitionDiagnostics:
    """Validate one definition JSON: pass the container layer first, then dispatch by `kind` to that kind's validator.

        The container layer only looks at `kind` and ignores all other fields: definitions of different kinds have
        different shapes, and judging one kind with another kind's schema would only produce a pile of secondary
        errors unrelated to the real problem.

    校验一份定义 JSON：先过容器层，再按 ``kind`` 分派到该 kind 的校验实现。

    容器层只认 ``kind``，其余字段一概不看：不同 kind 的定义不同构，用某一种 kind 的 schema 去
    判另一种只会报出一串与真正问题无关的次生错误。
    """
    container = tuple(_container_issues(document))
    if container or not isinstance(document, dict):
        return DefinitionDiagnostics(errors=container)
    return _KIND_VALIDATORS[str(document["kind"])](document)


def _validate_declarative(document: Mapping[str, Any]) -> DefinitionDiagnostics:
    """The two-layer gate for declarative definitions.

        When the structure layer has errors, the semantic layer is skipped: the placeholder and capability checks
        assume the field shapes hold, and continuing on a broken structure would only produce misleading secondary
        errors.

    声明式定义的两层闸门。

    结构层有错时不再跑语义层：占位符与能力检查都以字段形状成立为前提，在残缺结构上继续跑只会
    产出误导性的次生错误。
    """
    structural = tuple(_structural_issues(document))
    if structural:
        return DefinitionDiagnostics(errors=structural)
    checker = _SemanticChecker(document)
    checker.run()
    return DefinitionDiagnostics(errors=tuple(checker.errors), warnings=tuple(checker.warnings))


# `kind` → that kind's validator. The key set is every kind the validation layer recognizes, and the container layer's enum is derived from it, so the two cannot diverge.
#: ``kind`` → 该 kind 的校验实现。键集即校验层认得的全部 kind，容器层的枚举由它派生，两者不会分叉。
_KIND_VALIDATORS: Mapping[str, Callable[[Mapping[str, Any]], DefinitionDiagnostics]] = {
    DECLARATIVE_KIND: _validate_declarative,
    COMFYUI_KIND: validate_comfyui_definition,
}

# `kind` → the current version of that kind's definition format. The two kinds each have their own
# version line; comparing one against the other would only report a false version gap on a fully
# valid definition.
#: ``kind`` → 该 kind 的定义格式当前版本。两种 kind 各有一条版本线，拿一条去比另一条只会在完全
#: 合规的定义上报出假的版本落差。
_CURRENT_SCHEMA_VERSION_BY_KIND: Mapping[str, str] = {
    DECLARATIVE_KIND: CURRENT_SCHEMA_VERSION,
    COMFYUI_KIND: COMFYUI_SCHEMA_VERSION,
}


def current_schema_version(document: object) -> str:
    """The current version of the version line a definition belongs to.

        When `kind` is not recognized, fall back to the declarative line: the version tier is only a hint for the
        import confirmation, and the real gate is the validator. It already rejects a kind outside the registry
        outright, so inventing a version number here would be pointless.

    一份定义所属版本线的当前版本。

    ``kind`` 认不出时退回声明式那条线：版本档位只是给导入确认看的提示，真正的闸门是校验器——
    它对名录外的 kind 已经直接拒绝，此处再编一个版本号出来没有意义。
    """
    kind = document.get("kind") if isinstance(document, Mapping) else None
    return _CURRENT_SCHEMA_VERSION_BY_KIND.get(str(kind), CURRENT_SCHEMA_VERSION)


# ---------------------------------------------------------------- Container layer
# ---------------------------------------------------------------- 容器层


@cache
def _container_validator() -> Draft202012Validator:
    schema = {
        "type": "object",
        "required": ["kind"],
        "properties": {"kind": {"enum": sorted(_KIND_VALIDATORS)}},
    }
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _container_issues(document: Any) -> Iterator[DefinitionIssue]:
    for error in _container_validator().iter_errors(document):
        yield from translate_schema_error(error, removed_fields={})


# ---------------------------------------------------------------- Structure layer
# ---------------------------------------------------------------- 结构层


def _structural_issues(document: Any) -> Iterator[DefinitionIssue]:
    for error in _schema_validator().iter_errors(document):
        yield from translate_schema_error(most_specific(error), removed_fields=REMOVED_FIELD_REASONS)


# ---------------------------------------------------------------- Semantic layer
# ---------------------------------------------------------------- 语义层


class _Scope:
    """Visibility scope of a placeholder: the enclosing section decides whether reserved variables are usable, and locals are the loop variables introduced by `$each`.

    占位符的可见范围：所在节决定保留变量是否可用，locals 是 ``$each`` 引入的循环变量。
    """

    __slots__ = ("locals", "section")

    def __init__(self, *, section: str, locals_: frozenset[str] = frozenset()) -> None:
        self.section = section
        self.locals = locals_

    def with_locals(self, names: set[str]) -> _Scope:
        return _Scope(section=self.section, locals_=self.locals | frozenset(names))


class _SemanticChecker:
    """Run the semantic rules on a structurally valid definition, recording each violation as a diagnostic.

    在结构成立的定义上跑语义规则，逐条把违规记成诊断。
    """

    def __init__(self, document: Mapping[str, Any]) -> None:
        self._document = document
        self._media_type = definition_media_type(document)
        self._rules = MEDIA_TYPE_RULES[self._media_type]
        self._inputs: Mapping[str, Any] = document.get("inputs") or {}
        self._auth: Mapping[str, Any] = document.get("auth") or {}
        # `take: first` makes a list source one value (YouReel): it is used as a plain placeholder, not with $each
        # `take: first` 把列表素材变成单值（YouReel）：按普通占位符使用，不配 $each
        self._list_inputs = {
            name
            for name, decl in self._inputs.items()
            if decl.get("source") in LIST_INPUT_SOURCES and decl.get("take") != "first"
        }
        self._referenced_inputs: set[str] = set()
        self.errors: list[DefinitionIssue] = []
        self.warnings: list[DefinitionIssue] = []

    def run(self) -> None:
        self._check_auth_section()
        for section in ("submit", "poll", "result"):
            if section in self._document:
                self._check_request(section)
        self._check_enum_maps()
        self._check_defaults()
        self._check_status_map()
        self._check_inputs_referenced()
        self._check_input_sources()
        self._check_artifact_extract()
        self._check_capabilities()

    # ---- Records ---- / ---- 记录 ----

    def _error(self, path: str, code: DefinitionErrorCode, **params: Any) -> None:
        self.errors.append(DefinitionIssue(path, code, params))

    def _media_type_mismatch(self, path: str, name: str) -> DefinitionIssue:
        return DefinitionIssue(
            path,
            DefinitionErrorCode.MEDIA_TYPE_FIELD_NOT_ALLOWED,
            {"name": name, "media_type": self._media_type},
        )

    def _warn(self, path: str, code: DefinitionErrorCode, **params: Any) -> None:
        self.warnings.append(DefinitionIssue(path, code, params))

    # ---- auth ----

    def _check_auth_section(self) -> None:
        """The auth section check shares one implementation with ComfyUI definitions; only the variable scope is this kind's own.

        auth 节的检查与 ComfyUI 定义同一份实现，只有变量作用域是本 kind 自己的。
        """
        issues = check_auth_section(self._auth, variable_issues=self._auth_variable_issues)
        self.errors.extend(issues.errors)
        self.warnings.extend(issues.warnings)

    def _auth_variable_issues(self, path: str, name: str) -> list[DefinitionIssue]:
        """Variables in the auth section other than `api_key`: they go through the same scope check as the other sections.

                The auth section of a declarative definition may reference base variables such as `base_url` (credentials
                distributed per provider address), so this is not "reject everything except api_key"; instead the whole
                scope rule is applied with auth as the section.

        auth 节里 ``api_key`` 以外的变量：走与其余节同一条作用域判定。

        声明式定义的 auth 节允许引用 ``base_url`` 这类基础变量（凭证按供应商地址分发的形态），
        故这里不是「除 api_key 一律拒绝」，而是把整条作用域规则套在 auth 这个 section 上。
        """
        issue = self._variable_issue(name, path, _Scope(section="auth"))
        return [] if issue is None else [issue]

    # ---- Request section ---- / ---- 请求节 ----

    def _check_request(self, section: str) -> None:
        request: Mapping[str, Any] = self._document[section]
        scope = _Scope(section=section)
        url = request.get("url")
        self._scan_template(url, join_path(section, "url"), scope)
        for name, template in (request.get("headers") or {}).items():
            self._scan_template(template, join_path(join_path(section, "headers"), name), scope)
        self._check_header_names(join_path(section, "headers"), request.get("headers") or {})
        if "body" in request:
            self._scan_node(request["body"], join_path(section, "body"), scope)
        self._check_auth_collisions(section, request, url)
        self._check_extract(section, request.get("extract") or {})
        if section == "poll" and "task_id" not in placeholder_names(json.dumps(request, ensure_ascii=False)):
            self._warn("poll", DefinitionErrorCode.POLL_WITHOUT_TASK_ID)

    def _check_header_names(self, path: str, headers: Mapping[str, Any]) -> None:
        self.errors.extend(duplicate_header_issues(path, headers))

    def _check_auth_collisions(self, section: str, request: Mapping[str, Any], url: object) -> None:
        auth_headers = {name.lower() for name in (self._auth.get("headers") or {})}
        for name in request.get("headers") or {}:
            if name.lower() in auth_headers:
                self._error(
                    join_path(join_path(section, "headers"), name),
                    DefinitionErrorCode.AUTH_HEADER_CONFLICT,
                    header=name,
                )
        auth_query = set(self._auth.get("query") or {})
        for name in sorted(_url_query_names(url) & auth_query):
            self._error(join_path(section, "url"), DefinitionErrorCode.AUTH_QUERY_CONFLICT, param=name)

    def _check_extract(self, section: str, extract: Mapping[str, Any]) -> None:
        base = join_path(section, "extract")
        for key, spec in extract.items():
            if key in _ALL_ARTIFACT_KEYS and key not in self._rules.artifact_keys:
                self.errors.append(self._media_type_mismatch(join_path(base, key), key))
            if key == "usage":
                if not self._rules.usage_extract:
                    self.errors.append(self._media_type_mismatch(join_path(base, key), key))
                for usage_key, usage_spec in spec.items():
                    self._check_extract_spec(usage_spec, join_path(join_path(base, "usage"), usage_key))
                continue
            self._check_extract_spec(spec, join_path(base, key))

    def _check_extract_spec(self, spec: object, path: str) -> None:
        items = spec.get("paths", []) if isinstance(spec, dict) else spec
        if not isinstance(items, list):
            return
        for index, item in enumerate(items):
            item_path = join_path(path, index)
            if not isinstance(item, dict):
                self._check_json_path(item, item_path)
                continue
            self._check_json_path(item.get("path"), item_path)
            for then_index, then_path in enumerate(item.get("then") or []):
                self._check_json_path(then_path, join_path(join_path(item_path, "then"), then_index))

    def _check_json_path(self, source: object, path: str) -> None:
        try:
            parsed = parse_json_path(source)
        except JsonPathSubsetError as exc:
            self._error(path, exc.code, path_expression=exc.source, position=exc.position)
            return
        if parsed.has_wildcard:
            self._warn(path, DefinitionErrorCode.JSONPATH_WILDCARD_ORDER, path_expression=parsed.source)

    # ---- Template scan ---- / ---- 模板扫描 ----

    def _scan_node(self, node: object, path: str, scope: _Scope, *, in_array: bool = False) -> None:
        if isinstance(node, str):
            self._scan_template(node, path, scope)
            return
        if isinstance(node, list):
            for index, item in enumerate(node):
                self._scan_node(item, join_path(path, index), scope, in_array=True)
            return
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if key == "$when":
                if value not in self._inputs:
                    self._error(join_path(path, key), DefinitionErrorCode.WHEN_UNKNOWN_INPUT, name=str(value))
                elif scope.section != "submit":
                    self._error(join_path(path, key), DefinitionErrorCode.INPUT_OUT_OF_SCOPE, name=str(value))
                continue
            if key == "$each":
                self._scan_each(value, join_path(path, key), scope, in_array=in_array)
                continue
            self._scan_node(value, join_path(path, key), scope)

    def _scan_each(self, directive: Mapping[str, Any], path: str, scope: _Scope, *, in_array: bool) -> None:
        # Array positions spread elements and object positions spread key-value pairs: the two expansions produce different shapes, and swapping them has no executable meaning.
        # 数组位置铺元素、对象位置铺键值对：两种展开的产物形状不同，写反了没有可执行语义。
        if in_array != ("item" in directive):
            self._error(path, DefinitionErrorCode.EACH_POSITION_MISMATCH)
        # Inside a loop body `index` is always the ordinal: using it as the element alias makes the two values indistinguishable.
        # 循环体内 `index` 恒为序号：拿它当元素别名，两个值就再也分不开。
        if directive.get("as") == "index":
            self._error(join_path(path, "as"), DefinitionErrorCode.EACH_ALIAS_RESERVED, name="index")
        name = str(directive.get("in", "")).removeprefix("inputs.")
        if name not in self._list_inputs:
            self._error(join_path(path, "in"), DefinitionErrorCode.EACH_IN_NOT_LIST_INPUT, name=name)
        elif scope.section != "submit":
            self._error(join_path(path, "in"), DefinitionErrorCode.INPUT_OUT_OF_SCOPE, name=name)
        else:
            self._referenced_inputs.add(name)
        inner = scope.with_locals({str(directive.get("as")), "index"})
        for key in ("item", "key", "value"):
            if key in directive:
                self._scan_node(directive[key], join_path(path, key), inner)

    def _scan_template(self, template: object, path: str, scope: _Scope) -> None:
        if not isinstance(template, str):
            return
        for fragment in malformed_placeholders(template):
            self._error(path, DefinitionErrorCode.MALFORMED_PLACEHOLDER, fragment=fragment)
        for name in placeholder_names(template):
            self._check_variable(name, path, scope)

    def _check_variable(self, name: str, path: str, scope: _Scope) -> None:
        issue = self._variable_issue(name, path, scope)
        if issue is not None:
            self.errors.append(issue)

    def _variable_issue(self, name: str, path: str, scope: _Scope) -> DefinitionIssue | None:
        """Whether one placeholder reference is out of scope; if so, return that one diagnostic.

                Produce a diagnostic rather than recording it in place: the auth section check is driven by an
                implementation shared by both kinds, and it needs the diagnostic itself to file it by severity.

        一处占位符引用是否越界，越界即给出那一条诊断。

        产出诊断而非就地记账：auth 节的检查由两种 kind 共用的实现驱动，它要拿到诊断本身才能
        按严重度归列。
        """
        if name == "api_key":
            return None if scope.section == "auth" else DefinitionIssue(path, DefinitionErrorCode.API_KEY_OUTSIDE_AUTH)
        if name == "task_id":
            if scope.section in {"poll", "result"}:
                return None
            return DefinitionIssue(path, DefinitionErrorCode.TASK_ID_OUT_OF_SCOPE)
        if name == "result_id":
            return self._result_id_issue(path, scope)
        if name in scope.locals or name in self._rules.variables:
            return None
        if name.startswith("inputs."):
            return self._input_reference_issue(name.removeprefix("inputs."), path, scope)
        if name in _ALL_VARIABLES:
            return self._media_type_mismatch(path, name)
        return DefinitionIssue(path, DefinitionErrorCode.UNDECLARED_VARIABLE, {"name": name})

    def _result_id_issue(self, path: str, scope: _Scope) -> DefinitionIssue | None:
        if scope.section != "result":
            return DefinitionIssue(path, DefinitionErrorCode.RESULT_ID_OUT_OF_SCOPE)
        poll_extract = (self._document.get("poll") or {}).get("extract") or {}
        if "result_id" not in poll_extract:
            return DefinitionIssue(path, DefinitionErrorCode.RESULT_ID_WITHOUT_EXTRACT)
        return None

    def _input_reference_issue(self, name: str, path: str, scope: _Scope) -> DefinitionIssue | None:
        if name not in self._inputs:
            return DefinitionIssue(path, DefinitionErrorCode.UNDECLARED_VARIABLE, {"name": f"inputs.{name}"})
        if scope.section != "submit":
            return DefinitionIssue(path, DefinitionErrorCode.INPUT_OUT_OF_SCOPE, {"name": name})
        if name in self._list_inputs:
            return DefinitionIssue(path, DefinitionErrorCode.LIST_INPUT_REQUIRES_EACH, {"name": name})
        self._referenced_inputs.add(name)
        return None

    # ---- Dictionaries and capabilities ---- / ---- 字典与能力 ----

    def _check_enum_maps(self) -> None:
        allowed = self._rules.enum_map_variables
        for name in self._document.get("enum_maps") or {}:
            if name in allowed:
                continue
            path = join_path("enum_maps", name)
            if name in _ALL_ENUM_MAP_VARIABLES:
                self.errors.append(self._media_type_mismatch(path, name))
                continue
            self._error(
                path,
                DefinitionErrorCode.ENUM_MAP_VARIABLE_NOT_ALLOWED,
                variable=name,
                allowed=" / ".join(sorted(allowed)),
            )

    def _check_defaults(self) -> None:
        enum_maps: Mapping[str, Mapping[str, Any]] = self._document.get("enum_maps") or {}
        value_types = self._rules.default_value_types
        for name, value in (self._document.get("defaults") or {}).items():
            if name not in value_types:
                path = join_path("defaults", name)
                if name in _ALL_DEFAULTABLE_VARIABLES:
                    self.errors.append(self._media_type_mismatch(path, name))
                    continue
                self._error(
                    path,
                    DefinitionErrorCode.DEFAULT_VARIABLE_NOT_ALLOWED,
                    variable=name,
                    allowed=" / ".join(sorted(value_types)),
                )
                continue
            expected = value_types[name]
            # bool is a subclass of int: True would pass as a valid duration / seed, so check it separately.
            # bool 是 int 的子类：True 会冒充合法的 duration / seed，反向单判。
            if not isinstance(value, expected) or (isinstance(value, bool) and expected is not bool):
                self._error(
                    join_path("defaults", name),
                    DefinitionErrorCode.DEFAULT_VALUE_TYPE_INVALID,
                    variable=name,
                    expected=expected.__name__,
                )
                continue
            # A default value is an ArcReel-side value and still goes through enum_maps at render time: if the
            # table has no entry, every request that omits the parameter fails at render time, so such a
            # definition should not be savable.
            # 缺省值写的是 ArcReel 侧的值，渲染时照常过 enum_maps：查不到表就等于每次未指定参数
            # 的请求都在渲染期失败，这种定义不该存得下来。
            mapping = enum_maps.get(name)
            if mapping is not None and enum_map_key(value) not in mapping:
                self._error(
                    join_path("defaults", name),
                    DefinitionErrorCode.DEFAULT_VALUE_NOT_IN_ENUM_MAP,
                    variable=name,
                    value=str(value),
                    allowed=" / ".join(sorted(mapping)),
                )

    def _check_status_map(self) -> None:
        for raw, target in (self._document.get("status_map") or {}).items():
            if target in CANONICAL_STATUSES:
                continue
            self._error(
                join_path("status_map", raw),
                DefinitionErrorCode.STATUS_MAP_TARGET_INVALID,
                target=str(target),
                allowed=" / ".join(sorted(CANONICAL_STATUSES)),
            )

    def _check_inputs_referenced(self) -> None:
        for name in self._inputs:
            if name not in self._referenced_inputs:
                self._error(join_path("inputs", name), DefinitionErrorCode.INPUT_NOT_REFERENCED)

    def _check_input_sources(self) -> None:
        for name, declaration in self._inputs.items():
            source = str(declaration.get("source"))
            if source not in self._rules.input_sources:
                self.errors.append(self._media_type_mismatch(join_path(join_path("inputs", name), "source"), source))

    def _check_artifact_extract(self) -> None:
        """The section that holds the artifact must contain at least one artifact extraction key for this media type.

                For video definitions this rule is already covered at the structure layer by `schema.json`, so it never
                fires for video here.

        产物所在节至少写一项本媒体类型的产物提取键。

        视频定义的这条规则由 ``schema.json`` 在结构层兜住，这里对视频不会再命中。
        """
        section = "result" if "result" in self._document else "poll"
        extract: Mapping[str, Any] = self._document[section].get("extract") or {}
        if not any(key in extract for key in self._rules.artifact_keys):
            self._error(
                join_path(section, "extract"),
                DefinitionErrorCode.ARTIFACT_EXTRACT_MISSING,
                keys=" / ".join(self._rules.artifact_keys),
            )

    def _check_capabilities(self) -> None:
        capabilities: Mapping[str, Any] = self._document.get("capabilities") or {}
        for name in capabilities:
            if name not in self._rules.capabilities:
                self.errors.append(self._media_type_mismatch(join_path("capabilities", name), name))
        required = self._rules.required_capabilities
        if required and not any(capabilities.get(name) is True for name in required):
            self._error(
                "capabilities",
                DefinitionErrorCode.CAPABILITY_NOT_DECLARED,
                allowed=" / ".join(required),
            )
        if self._media_type == "video":
            self._check_video_capabilities(capabilities)
        else:
            self._check_image_capabilities(capabilities)

    def _used_sources(self) -> set[object]:
        return {decl.get("source") for name, decl in self._inputs.items() if name in self._referenced_inputs}

    def _check_image_capabilities(self, capabilities: Mapping[str, Any]) -> None:
        """Image capabilities are declared explicitly, not derived from inputs; the declaration, the request shape and the reference image limit must agree with each other.

        图片能力显式声明，不从输入推导；声明与请求形状、参考图上限三者须互相一致。
        """
        image_to_image = capabilities.get("image_to_image") is True
        path = "capabilities.image_to_image"
        uses_reference_images = "reference_images" in self._used_sources()
        if image_to_image and not uses_reference_images:
            self._error(
                path,
                DefinitionErrorCode.CAPABILITY_DECLARED_WITHOUT_INPUT,
                capability="image_to_image",
                source="reference_images",
            )
        elif not image_to_image and uses_reference_images:
            self._error(
                path,
                DefinitionErrorCode.CAPABILITY_INPUT_WITHOUT_DECLARATION,
                capability="image_to_image",
                source="reference_images",
            )

        # The reference image limit is part of i2i: the orchestration layer trims reference images by it, and without it an i2i request would have no bound on how many images it carries.
        # 参考图上限是 i2i 的一部分：编排层按它裁剪参考图，缺了它 i2i 请求带几张图就没有边界。
        has_limit = _capability_is_on("max_reference_images", capabilities.get("max_reference_images"))
        if image_to_image and not has_limit:
            self._error(
                path,
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="image_to_image",
                requirement="max_reference_images > 0",
            )
        elif has_limit and not image_to_image:
            self._error(
                "capabilities.max_reference_images",
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="max_reference_images",
                requirement="image_to_image = true",
            )

        # A text-to-image request carries no reference images: a required reference image input would make every text-to-image call fail with missing assets before submission.
        # 文生图请求不带参考图：必需的参考图输入会让每一次文生图在提交前就判缺素材失败。
        if capabilities.get("text_to_image") is True and requires_image_input(self._inputs):
            self._error(
                "capabilities.text_to_image",
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="text_to_image",
                requirement="inputs.*.required = false",
            )

    def _check_video_capabilities(self, capabilities: Mapping[str, Any]) -> None:
        used_sources = self._used_sources()
        for capability, source in CAPABILITY_SOURCE_PAIRS:
            declared = _capability_is_on(capability, capabilities.get(capability))
            path = join_path("capabilities", capability)
            if declared and source not in used_sources:
                self._error(
                    path,
                    DefinitionErrorCode.CAPABILITY_DECLARED_WITHOUT_INPUT,
                    capability=capability,
                    source=source,
                )
            elif not declared and source in used_sources:
                self._error(
                    path,
                    DefinitionErrorCode.CAPABILITY_INPUT_WITHOUT_DECLARATION,
                    capability=capability,
                    source=source,
                )

        mode = capabilities.get("reference_audio_mode", ReferenceAudioMode.NONE.value)
        count = capabilities.get("max_reference_audio_count", 0)
        if not audio_capability_pair_is_coherent(mode=mode, count=count):
            self._error(
                "capabilities.reference_audio_mode",
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="reference_audio_mode",
                requirement="max_reference_audio_count > 0",
            )
        if capabilities.get("reference_audio_per_image") is True and mode != ReferenceAudioMode.DIRECT.value:
            self._error(
                "capabilities.reference_audio_per_image",
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="reference_audio_per_image",
                requirement="reference_audio_mode = direct",
            )
        if capabilities.get("first_frame_ratio_adaptive_only") is True and capabilities.get("first_frame") is not True:
            self._error(
                "capabilities.first_frame_ratio_adaptive_only",
                DefinitionErrorCode.CAPABILITY_INCOHERENT,
                capability="first_frame_ratio_adaptive_only",
                requirement="first_frame = true",
            )

        declared_t2v = capabilities.get("text_to_video")
        if isinstance(declared_t2v, bool):
            requires_image = requires_image_input(self._inputs)
            if declared_t2v is requires_image:
                self._error(
                    "capabilities.text_to_video",
                    DefinitionErrorCode.CAPABILITY_INCOHERENT,
                    capability="text_to_video",
                    requirement=f"text_to_video = {str(not requires_image).lower()}",
                )


def _capability_is_on(capability: str, value: object) -> bool:
    if capability == "max_reference_images":
        # Same rule as the schema's integer: an integral float such as 1.0 counts as an integer, and booleans do not count.
        # 与 schema 的 integer 同口径：1.0 这类整数值浮点数按整数计，布尔值不算数。
        return isinstance(value, int | float) and not isinstance(value, bool) and value == int(value) and value > 0
    if capability == "reference_audio_mode":
        return value is not None and value != "none"
    return value is True


def _url_query_names(url: object) -> set[str]:
    if not isinstance(url, str) or "?" not in url:
        return set()
    query = url.split("?", 1)[1].split("#", 1)[0]
    # Compare by the names as parsed by the server: `%74oken` and `api+key` are the same parameter as
    # `token` and `api key` respectively, and comparing them verbatim would miss duplicate names.
    # Decoding follows parse_qsl, matching the usual query string parsing.
    # 按服务端解析后的名字比对：`%74oken`、`api+key` 与 `token`、`api key` 分别是同一个参数，
    # 原样比对会漏掉重名。解码口径取 parse_qsl，与查询串的通行解析一致。
    return {name for name, _ in parse_qsl(query, keep_blank_values=True)}
