"""可灵 Kling 共享工具：JWT HS256 鉴权管理器 + base URL + 异步任务响应解析。

供 image_backends / video_backends / 连接测试复用。可灵官方走 JWT HS256 鉴权（access_key 作
``iss``、secret_key 签名、约 30 分钟过期），图像/视频均为异步任务（提交→轮询 task_id→取 url）。

- ``KLING_BASE_URL`` — 官方 base（含 ``/v1``）。
- ``KlingJWTManager`` — HS256 token 管理器：缓存 token，**每次取用前检查过期、距过期 <60s 按需重签**
  （异步渲染可能超单 token 寿命，不能实例级签一次）；时钟可注入（测试不依赖真实墙钟）。
- ``kling_bearer_headers`` — bearer 模式旁路 JWT、用静态 api_key 的鉴权头。
- 异步任务响应解析：``code`` 信封错误、``data.task_id``、``data.task_status``
  （submitted/processing/succeed/failed）、``data.task_result.{videos,images}[].url``。
- 新版 API（模型名写在路径里，只收 API Key）：``KLING_MODEL_PATH_BASE_URL`` 不带 ``/v1``；提交响应取 ``data.id``，
  ``GET /tasks?task_ids=`` 的 ``data[]`` 里取 ``status``（submitted/processing/succeeded/failed）、
  ``outputs[type=video|image].url`` 与计费时长 ``usage.output_duration``。
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable, Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

import jwt

from lib.config.url_utils import strip_base_url_version
from lib.db.repositories.usage_repo import MAX_BILLED_DURATION_SECONDS

# Official base (including /v1), following the ark_shared.ARK_BASE_URL convention. The official domestic domain has moved from api.klingai.com
# to api-beijing.klingai.com (the old domain still works and hasn't been forcibly retired); this only affects new users without an explicitly
# configured base_url; registry.default_base_url mirrors this value (keep both consistent, single source of truth).
KLING_BASE_URL = "https://api-beijing.klingai.com/v1"
KLING_MODEL_PATH_BASE_URL = "https://api-beijing.klingai.com"

_TOKEN_TTL_SECONDS = 1800
_TOKEN_NBF_SKEW_SECONDS = 5
# re-sign when <60s from expiry, so the token doesn't expire mid-way through long tasks.
_TOKEN_REFRESH_MARGIN_SECONDS = 60

# Terminal states of async video tasks: succeed / failed; intermediate states submitted / processing keep polling.
KLING_STATUS_SUCCEED = "succeed"
KLING_STATUS_FAILED = "failed"
_TERMINAL_STATES = frozenset({KLING_STATUS_SUCCEED, KLING_STATUS_FAILED})


class KlingJWTManager:
    """Kling JWT HS256 token manager (re-signs on demand, injectable clock).

    payload = ``{"iss": access_key, "exp": now+1800, "nbf": now-5}``, signed with secret_key.
    The token is cached; ``token()`` checks before each use: reuse the cache when >60s from expiry, otherwise re-sign. HS256
    encoding costs almost nothing, so the cache only saves repeated encoding -- the point is automatic re-signing when long
    tasks (>30 minutes of async rendering) outlive a single token.
    """

    def __init__(
        self,
        access_key: str,
        secret_key: str,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._access_key = access_key
        self._secret_key = secret_key
        self._clock = clock
        self._cached_token: str | None = None
        self._expires_at: float = 0.0

    def token(self) -> str:
        """Return a valid token: reuse the cache when >60s from expiry, otherwise re-sign on demand."""
        now = self._clock()
        if self._cached_token is not None and self._expires_at - now > _TOKEN_REFRESH_MARGIN_SECONDS:
            return self._cached_token
        return self._mint(now)

    def _mint(self, now: float) -> str:
        exp = int(now) + _TOKEN_TTL_SECONDS
        payload = {
            "iss": self._access_key,
            "exp": exp,
            "nbf": int(now) - _TOKEN_NBF_SKEW_SECONDS,
        }
        token = jwt.encode(
            payload,
            self._secret_key,
            algorithm="HS256",
            headers={"alg": "HS256", "typ": "JWT"},
        )
        self._cached_token = token
        self._expires_at = exp
        return token

    def auth_headers(self) -> dict[str, str]:
        """Auth headers (each use triggers an expiry check + on-demand re-signing)."""
        return {
            "Authorization": f"Bearer {self.token()}",
            "Content-Type": "application/json",
        }


def kling_bearer_headers(api_key: str) -> dict[str, str]:
    """Bearer mode (custom endpoint): bypasses the JWT manager, auth headers with a static api_key."""
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def resolve_kling_jwt_credentials(access_key: str | None, secret_key: str | None) -> tuple[str, str]:
    """Validate and normalize Kling's JWT key pair; raises if either is missing (no env fallback)."""
    ak = (access_key or "").strip()
    sk = (secret_key or "").strip()
    if not ak or not sk:
        raise ValueError("Enter the Kling Access Key and Secret Key on the settings page")
    return ak, sk


def resolve_kling_api_key(api_key: str | None) -> str:
    """Validate and normalize the bearer-mode static api_key; raises if missing.

    Two call paths in bearer mode share this validation: custom endpoints (relay Bearer key) and the built-in provider's
    single API Key mode, so the error message doesn't refer specifically to either.
    """
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Enter the Kling API Key")
    return key


def kling_auth_mode(credentials: Mapping[str, str | None]) -> Literal["bearer", "jwt"]:
    """Decide auth_mode by credential shape: a non-empty ``api_key`` takes precedence as bearer, otherwise jwt (access_key + secret_key).

    The built-in provider construction (backend_assembly._build_kling) and the connection test (providers._test_kling) share
    this decision, so the business rule "api_key first" isn't written in two places where a change might update one and miss the other.

    Check for empty after ``.strip()``: a whitespace-only api_key (e.g. a blank string from a mistaken paste) shouldn't be
    judged as filled-in bearer mode and silently swallow valid access_key/secret_key present at the same time
    (resolve_kling_api_key's check for blank input only fires afterwards, so this decision must agree with it first).
    """
    api_key = credentials.get("api_key")
    return "bearer" if api_key and api_key.strip() else "jwt"


def image_to_base64(image_path: Path) -> str:
    """Local image → plain base64 string (Kling image / image_tail accept a URL or base64, without a data URI prefix)."""
    return base64.b64encode(image_path.read_bytes()).decode("ascii")


def _as_dict(value: object) -> dict:
    """Normalize any value to a dict: non-dicts (None / list / str and other abnormal upstream structures) all return an empty dict."""
    return value if isinstance(value, dict) else {}


def _as_str(value: object) -> str:
    """Normalize any value to str: non-str (including explicit None) all return an empty string, so null isn't formatted as the literal 'None'."""
    return value if isinstance(value, str) else ""


def _code_error(scope: dict, message_key: str) -> str | None:
    """Build an error description from ``scope``'s ``code`` / ``scope[message_key]``; ``code`` 0 or missing → None.

    ``code`` is normalized to int before comparing: bearer / relay endpoints may serialize code as a string (``"0"``) or a
    float, and a direct ``code != 0`` would misjudge the string ``"0"`` as an error; unparseable codes are always treated
    as errors, exposing the original value.
    """
    code = scope.get("code")
    if code is None:
        return None
    try:
        is_error = int(float(code)) != 0
    except (TypeError, ValueError, OverflowError):
        is_error = True
    if is_error:
        return f"Kling API code={code}: {_as_str(scope.get(message_key))}".strip()
    return None


def kling_response_error(payload: object) -> str | None:
    """``code != 0`` → error description; 0 or missing → None.

    All Kling responses carry a top-level ``code`` / ``message``, with 0 meaning success. Failures of the submit/query
    endpoints themselves (auth, invalid parameters, etc.) surface here (auth failures etc. may also come as 4xx, caught by
    submit_post / raise_for_status).

    Some endpoints (e.g. ``account/costs``) additionally embed a business-level ``code`` / ``msg`` inside ``data`` --
    separate from the top-level envelope status, referring specifically to the success/failure of that business query (e.g.
    invalid parameter, resource pack doesn't exist); after the top level passes this layer is checked too, and non-zero at
    either layer counts as an error. The ``data`` of submit/poll endpoints (``task_id`` / ``task_status`` etc.) has no
    ``code`` key, so this check is a no-op for them.

    ``payload`` is normalized to a dict: relay endpoints / abnormal gateways may return non-object JSON (arrays, strings,
    etc.), treated as an empty dict (no ``code`` key → no error), avoiding AttributeError from ``.get()``.
    """
    payload = payload if isinstance(payload, dict) else {}
    return _code_error(payload, "message") or _code_error(_as_dict(payload.get("data")), "msg")


def extract_kling_task_id(submit_payload: dict) -> str:
    """Extract ``data.task_id`` from the submit response; if missing, raise per the code error or as is."""
    task_id = _as_dict(submit_payload.get("data")).get("task_id")
    if not task_id:
        reason = kling_response_error(submit_payload)
        raise RuntimeError(reason or f"Kling submit response is missing task_id: {submit_payload}")
    return str(task_id)


def kling_task_status(payload: dict) -> str | None:
    """``data.task_status`` of the query response (submitted/processing/succeed/failed)."""
    return _as_dict(payload.get("data")).get("task_status")


def is_kling_task_terminal(payload: dict) -> bool:
    """succeed / failed are terminal and stop polling; anything else (including unknown/empty) keeps polling."""
    return kling_task_status(payload) in _TERMINAL_STATES


def kling_task_failure_reason(payload: dict) -> str | None:
    """``task_status=failed`` or a top-level ``code`` hard error → error description; otherwise None.

    succeed / intermediate states return None (intermediate states are judged not done by is_terminal and keep polling).
    """
    err = kling_response_error(payload)
    if err is not None:
        return err
    if kling_task_status(payload) == KLING_STATUS_FAILED:
        data = _as_dict(payload.get("data"))
        return (f"Kling task failed task_id={data.get('task_id')}: {_as_str(data.get('task_status_msg'))}").strip()
    return None


def _extract_task_result_urls(payload: dict, collection_key: str) -> list[str]:
    """Extract the list of ``data.task_result.{collection_key}[].url`` from a succeed query response (empty for invalid structures)."""
    result = _as_dict(_as_dict(payload.get("data")).get("task_result"))
    items = result.get(collection_key)
    urls: list[str] = []
    if isinstance(items, list):
        for item in items:
            url = _as_dict(item).get("url")
            if isinstance(url, str) and url:
                urls.append(url)
    return urls


def extract_kling_video_url(payload: dict) -> str:
    """Extract ``data.task_result.videos[0].url`` from a succeed query response."""
    for url in _extract_task_result_urls(payload, "videos"):
        return url
    reason = kling_response_error(payload)
    raise RuntimeError(reason or f"Kling video task completed but the video URL is missing: {payload}")


def extract_kling_image_urls(payload: dict) -> list[str]:
    """Extract the list of ``data.task_result.images[].url`` from a succeed query response (in image order).

    Kling async image tasks can produce several images at once (``n`` / image sets); return all valid URLs, and the backend
    takes the first one to store as needed. If no valid URL is present, raise per the code error or as is (fail-loud,
    symmetric with fetching the video url).
    """
    urls = _extract_task_result_urls(payload, "images")
    if urls:
        return urls
    reason = kling_response_error(payload)
    raise RuntimeError(reason or f"Kling image task completed but the image URL is missing: {payload}")


KLING_MODEL_PATH_SUCCEEDED = "succeeded"
_MODEL_PATH_TERMINAL_STATES = frozenset({KLING_MODEL_PATH_SUCCEEDED, KLING_STATUS_FAILED})


def kling_model_path_base_url(base_url: str | None) -> str:
    """新版 API 的 base_url：补协议、去尾斜杠并剥去末尾的版本段（如内置供应商默认值里的 ``/v1``）。

    未配置时取 :data:`KLING_MODEL_PATH_BASE_URL`。剥版本段即路径覆盖的 ``strip_version`` 规则。
    """
    stripped = (base_url or "").strip().rstrip("/")
    if not stripped:
        return KLING_MODEL_PATH_BASE_URL
    if "://" not in stripped:
        stripped = f"https://{stripped}"
    return strip_base_url_version(stripped)


def kling_model_path_task_id(submit_payload: dict) -> str:
    """从新版 API 的提交响应提取 ``data.id``；缺失则按 code 错误或原样抛出。"""
    task_id = _as_dict(submit_payload.get("data")).get("id")
    if not task_id:
        reason = kling_response_error(submit_payload)
        raise RuntimeError(reason or f"Kling submit response is missing task_id: {submit_payload}")
    return str(task_id)


def kling_model_path_task(payload: dict) -> dict:
    """``GET /tasks?task_ids=<id>`` 响应里本次查询的那条任务（``data`` 是数组，按单个 id 查询只有一条）。"""
    data = payload.get("data")
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                return item
    return {}


def kling_model_path_status(payload: dict) -> str | None:
    status = kling_model_path_task(payload).get("status")
    return status if isinstance(status, str) else None


def is_kling_model_path_terminal(payload: dict) -> bool:
    """succeeded / failed 为终态；其余（含未知、查询结果为空）继续轮询。"""
    return kling_model_path_status(payload) in _MODEL_PATH_TERMINAL_STATES


def kling_model_path_failure_reason(payload: dict) -> str | None:
    """顶层 ``code`` 硬错误或 ``status=failed`` → 错误描述（失败原因在任务的 ``message``）；否则 None。"""
    err = kling_response_error(payload)
    if err is not None:
        return err
    task = kling_model_path_task(payload)
    if task.get("status") == KLING_STATUS_FAILED:
        return f"Kling task failed task_id={_as_str(task.get('id'))}: {_as_str(task.get('message'))}".strip()
    return None


def extract_kling_model_path_video_url(payload: dict) -> str:
    """从 succeeded 的查询响应提取 ``outputs[]`` 里首个 ``type=video`` 的 ``url``（不取含水印版本）。"""
    outputs = kling_model_path_task(payload).get("outputs")
    if isinstance(outputs, list):
        for item in outputs:
            output = _as_dict(item)
            url = output.get("url")
            if output.get("type") == "video" and isinstance(url, str) and url:
                return url
    reason = kling_response_error(payload)
    raise RuntimeError(reason or f"Kling video task completed but the video URL is missing: {payload}")


def kling_model_path_image_urls(payload: dict) -> list[str]:
    """从新版 API 查询响应的 ``outputs[]`` 按序提取全部 ``type=image`` 的无水印 ``url``。"""
    outputs = kling_model_path_task(payload).get("outputs")
    urls: list[str] = []
    if isinstance(outputs, list):
        for item in outputs:
            output = _as_dict(item)
            url = output.get("url")
            if output.get("type") == "image" and isinstance(url, str) and url:
                urls.append(url)
    return urls


def extract_kling_model_path_image_urls(payload: dict) -> list[str]:
    """从 succeeded 的新版 API 查询响应提取 ``outputs[type=image].url`` 列表；为空时 fail-loud。"""
    urls = kling_model_path_image_urls(payload)
    if urls:
        return urls
    reason = kling_response_error(payload)
    raise RuntimeError(reason or f"Kling image task finished but the image URL is missing: {payload}")


def kling_model_path_output_duration(payload: dict) -> int | None:
    """``usage.output_duration``：官方用于计费核算的输出时长（秒，字符串），只在任务结束且有用量时返回。

    按 half-up 取整；缺失、非正、无法解析或超出 ``MAX_BILLED_DURATION_SECONDS`` 时回 None，由调用方回落请求时长。
    """
    raw = _as_dict(kling_model_path_task(payload).get("usage")).get("output_duration")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = Decimal(str(raw))
        if not 0 < value <= MAX_BILLED_DURATION_SECONDS:
            return None
        seconds = int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None
