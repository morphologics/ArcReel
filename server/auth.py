"""
Core authentication module

Provides password generation, JWT token creation/verification, credential checking, etc. Also supports API Key
authentication (Bearer tokens with the `arc-` prefix).

Credentials are passed only via the ``Authorization`` header; session credentials in query param form are not
accepted. Native browser requests (``<img>`` / ``<video>`` src and native download navigation) cannot carry that
header:
- The export download endpoint uses a short-lived download token (``purpose=download``) as the only query param
  authentication method
- Static media files require no authentication
SSE is consumed by the frontend with fetch carrying the header, and uses the same dependency as ordinary protected
endpoints (see ``docs/adr/0071``).

认证核心模块

提供密码生成、JWT token 创建/验证、凭据校验等功能。
同时支持 API Key 认证（`arc-` 前缀的 Bearer token）。

凭证只经 ``Authorization`` header 传递，不接受 query param 形态的会话凭证。
浏览器原生请求（``<img>`` / ``<video>`` src 与原生下载导航）带不了该 header：
- 导出下载端点使用短时效下载 token（``purpose=download``）作为 query param 唯一认证方式
- 静态媒体文件不要求认证
SSE 由前端以 fetch 带 header 消费，与普通受保护端点走同一依赖（见 ``docs/adr/0071``）。
"""

import hashlib
import logging
import os
import secrets
import string
import time
from collections import OrderedDict
from datetime import UTC
from pathlib import Path
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict

from lib import PROJECT_ROOT
from lib.infra.api_errors import ApiError
from lib.infra.data_root_layout import DataRootLayout

logger = logging.getLogger(__name__)


class CurrentUserInfo(BaseModel):
    """Current authenticated user info."""

    id: str
    sub: str
    role: str = "admin"

    model_config = ConfigDict(frozen=True)


# JWT signing key cache / JWT 签名密钥缓存
_cached_token_secret: str | None = None

# Token validity: 7 days / Token 有效期：7 天
TOKEN_EXPIRY_SECONDS = 7 * 24 * 3600

# Anonymous user identifier returned when authentication is off / 关闭认证时返回的匿名用户标识
_ANONYMOUS_USER_SUB = "local"

# Env values treated as "authentication off". The empty string is not included: a mistaken `AUTH_ENABLED=` in .env
# should fall back to the default (on), avoiding a silent fail-open.
# 视为"关闭认证"的 env 取值。空串不在内 —— .env 误写 `AUTH_ENABLED=` 应回退到默认（开启），
# 避免静默 fail-open。
_AUTH_DISABLED_VALUES = frozenset({"false", "0", "no", "off"})


def is_auth_enabled() -> bool:
    """Parse the ``AUTH_ENABLED`` env. Defaults to ``true`` to keep existing deployment behavior; an empty value also
    uses the default.

    ``false`` / ``0`` / ``no`` / ``off`` are all treated as off (case-insensitive).

    ``AUTH_ENABLED`` env 解析。默认 ``true``，保持现有部署行为；空值也按默认。

    ``false`` / ``0`` / ``no`` / ``off`` 一律视为关闭（不区分大小写）。
    """
    return os.environ.get("AUTH_ENABLED", "true").strip().lower() not in _AUTH_DISABLED_VALUES


def warn_if_auth_disabled() -> None:
    """When authentication is off, log a WARNING that no management API requires authentication.

    认证关闭时输出一条 WARNING，提示全部管理接口无需认证。"""
    if is_auth_enabled():
        return
    logger.warning(
        "AUTH_ENABLED=false: all management endpoints are accessible without authentication. "
        "This mode is only for local environments protected by a separate network boundary; "
        "keep auth on for remote deployments"
    )


def _anonymous_user() -> "CurrentUserInfo":
    """The fixed anonymous user returned when authentication is off.

    关闭认证时返回的固定匿名用户。"""
    from lib.db.base import DEFAULT_USER_ID

    return CurrentUserInfo(id=DEFAULT_USER_ID, sub=_ANONYMOUS_USER_SUB, role="admin")


# OAuth2 scheme
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token", auto_error=False)

# Password hashing / 密码哈希
_password_hash = PasswordHash.recommended()
_cached_password_hash: str | None = None


def generate_password(length: int = 16) -> str:
    """Generate a random alphanumeric password

    生成随机字母数字密码"""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def get_token_secret() -> str:
    """Get the JWT signing key

    An explicitly set, non-empty ``AUTH_TOKEN_SECRET`` takes precedence; if unset, use the key persisted in the data
    directory, generated on first use and reused after restarts, so logged-in sessions survive a restart.

    获取 JWT 签名密钥

    显式设置的非空 ``AUTH_TOKEN_SECRET`` 优先；未设置时使用数据目录里持久化的密钥，
    首次使用时生成，重启后沿用，已登录会话不因重启失效。
    """
    global _cached_token_secret

    env_secret = os.environ.get("AUTH_TOKEN_SECRET")
    if env_secret:
        return env_secret

    if _cached_token_secret is None:
        _cached_token_secret = _load_or_create_persisted_token_secret()
    return _cached_token_secret


def reset_token_secret_for_tests() -> None:
    """Clear the in-process cached signing key, simulating a process restart.

    清掉进程内缓存的签名密钥，模拟进程重启。"""
    global _cached_token_secret
    _cached_token_secret = None


def ensure_token_secret() -> None:
    """Resolve the signing key ahead of time at startup so the request path no longer reads or writes the key file.

    启动时预先解析签名密钥，请求路径上不再读写密钥文件。"""
    get_token_secret()


def _load_or_create_persisted_token_secret() -> str:
    """Read the signing key from the data directory; if missing, generate it and write it with 0600.

    On read/write failure fall back to an in-process random key without blocking startup; in that case logged-in
    sessions become invalid after a restart.

    读取数据目录里的签名密钥，不存在则生成并以 0600 写入。

    读写失败时退回进程内随机密钥，不阻断启动；此时重启后已登录会话失效。
    """
    path = DataRootLayout.current().auth_token_secret_path
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        existing = ""
    except OSError:
        logger.warning(
            "Cannot read JWT signing key file %s; using a temporary key for this run. "
            "Fix it and restart, or set AUTH_TOKEN_SECRET",
            path,
        )
        return secrets.token_hex(32)

    if existing:
        return existing

    secret = secrets.token_hex(32)
    try:
        _write_owner_only(path, secret)
    except OSError:
        logger.warning(
            "Cannot write JWT signing key file %s; using a temporary key for this run, "
            "so a restart will require logging in again. Check the data directory permissions or set AUTH_TOKEN_SECRET",
            path,
        )
        return secret
    logger.info("AUTH_TOKEN_SECRET is not set; generated a JWT signing key and saved it to %s", path)
    return secret


def _write_owner_only(path: Path, content: str) -> None:
    """Write a temp file in the same directory first (created as 0600), then swap it in, so a failure midway leaves no
    half-written key file.

    先写同目录临时文件（创建即 0600）再换入，中途失败不留下半个密钥文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # hard-delete: infra -- temp signing key file whose write failed / 写入失败的签名密钥临时文件
        raise


def create_token(username: str, *, expiry_seconds: int = TOKEN_EXPIRY_SECONDS) -> str:
    """Create a JWT token

    Args:
        username: user name
        expiry_seconds: token validity in seconds; web login keeps 7 days, the embedded Agent uses a short lifetime.

    Returns:
        JWT token string

    创建 JWT token

    Args:
        username: 用户名
        expiry_seconds: token 有效秒数；网页登录沿用 7 天，内嵌 Agent 使用短时效。

    Returns:
        JWT token 字符串
    """
    now = time.time()
    payload = {
        "sub": username,
        "iat": now,
        "exp": now + expiry_seconds,
    }
    return jwt.encode(payload, get_token_secret(), algorithm="HS256")


def verify_token(token: str) -> dict | None:
    """Verify a session JWT token

    Tokens with a ``purpose`` claim (such as download tokens) are only for the matching endpoint to verify itself
    and are not session credentials.

    Args:
        token: JWT token string

    Returns:
        payload dict on success, None on failure

    验证会话 JWT token

    带 ``purpose`` 声明的 token（如下载 token）只供对应端点自行校验，不作为会话凭据。

    Args:
        token: JWT token 字符串

    Returns:
        成功返回 payload dict，失败返回 None
    """
    try:
        payload = jwt.decode(token, get_token_secret(), algorithms=["HS256"])
    except (jwt.InvalidTokenError, jwt.ExpiredSignatureError):
        return None
    if "purpose" in payload:
        return None
    return payload


DOWNLOAD_TOKEN_EXPIRY_SECONDS = 300  # 5 minutes / 5 分钟


def create_download_token(username: str, project_name: str) -> str:
    """Issue a short-lived download token, used to authenticate native browser downloads

    签发短时效下载 token，用于浏览器原生下载认证"""
    now = time.time()
    payload = {
        "sub": username,
        "project": project_name,
        "purpose": "download",
        "iat": now,
        "exp": now + DOWNLOAD_TOKEN_EXPIRY_SECONDS,
    }
    return jwt.encode(payload, get_token_secret(), algorithm="HS256")


def verify_download_token(token: str, project_name: str) -> dict:
    """Verify a download token

    Returns:
        payload dict on success

    Raises:
        jwt.ExpiredSignatureError: token has expired
        jwt.InvalidTokenError: token is invalid
        ValueError: purpose or project does not match

    验证下载 token

    Returns:
        成功返回 payload dict

    Raises:
        jwt.ExpiredSignatureError: token 已过期
        jwt.InvalidTokenError: token 无效
        ValueError: purpose 或 project 不匹配
    """
    if not is_auth_enabled():
        return {
            "sub": _ANONYMOUS_USER_SUB,
            "project": project_name,
            "purpose": "download",
        }
    payload = jwt.decode(token, get_token_secret(), algorithms=["HS256"])
    if payload.get("purpose") != "download":
        raise ValueError("token purpose mismatch")
    if payload.get("project") != project_name:
        raise ValueError("token project mismatch")
    return payload


def _get_password_hash() -> str:
    """Get the hash of the current password (cached)

    获取当前密码的哈希值（缓存）"""
    global _cached_password_hash
    if _cached_password_hash is None:
        raw = os.environ.get("AUTH_PASSWORD", "")
        _cached_password_hash = _password_hash.hash(raw)
    return _cached_password_hash


def check_credentials(username: str, password: str) -> bool:
    """Check user name and password (using hash comparison)

    Read from the AUTH_USERNAME (default admin) and AUTH_PASSWORD environment variables. Hash verification runs even
    when the user name does not match, to prevent timing attacks.

    Returns True unconditionally when ``AUTH_ENABLED=false``.

    校验用户名密码（使用哈希比对）

    从 AUTH_USERNAME（默认 admin）和 AUTH_PASSWORD 环境变量读取。
    即使用户名不匹配也执行哈希验证，防止时序攻击。

    ``AUTH_ENABLED=false`` 时无条件返回 True。
    """
    if not is_auth_enabled():
        return True
    expected_username = os.environ.get("AUTH_USERNAME", "admin")
    pw_hash = _get_password_hash()
    username_ok = secrets.compare_digest(username, expected_username)
    password_ok = _password_hash.verify(password, pw_hash)
    return username_ok and password_ok


def ensure_auth_password(env_path: str | None = None) -> str:
    """Make sure AUTH_PASSWORD is set

    If the AUTH_PASSWORD environment variable is empty, generate a password automatically, put it in the
    environment, write it back to the .env file, and print it to the console with logger.warning.

    The whole step is skipped when ``AUTH_ENABLED=false`` (no generation, no write-back).

    Args:
        env_path: .env file path, defaults to the .env in the project root directory

    Returns:
        The current AUTH_PASSWORD value; empty string when authentication is off.

    确保 AUTH_PASSWORD 已设置

    如果 AUTH_PASSWORD 环境变量为空，自动生成密码，写入环境变量，
    回写到 .env 文件，并用 logger.warning 输出到控制台。

    ``AUTH_ENABLED=false`` 时整个步骤跳过（不生成、不回写）。

    Args:
        env_path: .env 文件路径，默认为项目根目录的 .env

    Returns:
        当前的 AUTH_PASSWORD 值；关闭认证时返回空串。
    """
    if not is_auth_enabled():
        return ""
    password = os.environ.get("AUTH_PASSWORD")
    if password:
        return password

    # Generate a password automatically / 自动生成密码
    password = generate_password()
    os.environ["AUTH_PASSWORD"] = password

    # Write back to the .env file / 回写到 .env 文件
    if env_path is None:
        env_path = str(PROJECT_ROOT / ".env")

    env_file = Path(env_path)
    try:
        if env_file.exists():
            try:
                lines = env_file.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                # An old .env may use a local encoding such as cp936 / ANSI (early Windows users wrote Chinese
                # comments/values); do not force an overwrite, to avoid losing user content, just log and skip the
                # automatic write-back. The password in the process has already been set in os.environ, so it still
                # works for this startup, it is just not persisted.
                # 历史 .env 可能用 cp936 / ANSI 等本地编码（早期 Windows 用户写过中文注释/值）；
                # 不强制覆写以免丢失用户内容，仅 log 并跳过自动回写。
                # 进程内 password 已 set 到 os.environ，本次启动仍可用，只是不持久化。
                logger.warning(
                    "Cannot decode %s as UTF-8; skipping the automatic AUTH_PASSWORD write-back. "
                    "Re-save the file as UTF-8 and restart to persist the generated password",
                    env_path,
                )
                return password
            new_lines = []
            found = False
            for line in lines:
                if not found and line.strip().startswith("AUTH_PASSWORD="):
                    new_lines.append(f"AUTH_PASSWORD={password}")
                    found = True
                else:
                    new_lines.append(line)
            if not found:
                new_lines.append(f"AUTH_PASSWORD={password}")
            new_content = "\n".join(new_lines) + "\n"
            # Write in place (truncate + write) to keep the inode, compatible with Docker bind mounts
            # 使用原地写入（truncate + write）保留 inode，兼容 Docker bind mount
            with open(env_file, "r+", encoding="utf-8") as f:
                f.seek(0)
                f.write(new_content)
                f.truncate()
        else:
            env_file.write_text(f"AUTH_PASSWORD={password}\n", encoding="utf-8")
    except OSError:
        logger.warning("Cannot write .env file: %s", env_path)

    logger.warning(
        "An authentication password was generated automatically; see the AUTH_PASSWORD field in the .env file"
    )
    return password


# ---------------------------------------------------------------------------
# API Key authentication support
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# API Key 认证支持
# ---------------------------------------------------------------------------

API_KEY_PREFIX = "arc-"
API_KEY_CACHE_TTL = 300  # 5 minutes / 5 分钟

# LRU cache: key_hash -> (payload_dict | None, expires_at_timestamp)
# payload None means the key does not exist or has expired (negative cache)
# LRU via OrderedDict: move_to_end on hit, popitem(last=False) on eviction
# LRU 缓存：key_hash → (payload_dict | None, expires_at_timestamp)
# payload 为 None 表示 key 不存在或已过期（负缓存）
# 使用 OrderedDict 实现 LRU：命中时 move_to_end，淘汰时 popitem(last=False)
_api_key_cache: OrderedDict[str, tuple[dict | None, float]] = OrderedDict()
_API_KEY_CACHE_MAX = 512


def hash_api_key(key: str) -> str:
    """Compute the SHA-256 hash of an API Key.

    计算 API Key 的 SHA-256 哈希。"""
    return hashlib.sha256(key.encode()).hexdigest()


def invalidate_api_key_cache(key_hash: str) -> None:
    """Immediately remove the cache entry for the given key_hash (called when a key is deleted).

    立即清除指定 key_hash 的缓存条目（key 删除时调用）。"""
    _api_key_cache.pop(key_hash, None)


def _get_cached_api_key_payload(key_hash: str) -> tuple[bool, dict | None]:
    """Look up in the cache. Returns (hit, payload or None). On a hit the entry is moved to the end (LRU).

    从缓存中查找。返回 (命中, payload 或 None)。命中时将条目移至末尾（LRU）。"""
    entry = _api_key_cache.get(key_hash)
    if entry is None:
        return False, None
    payload, expiry = entry
    if time.monotonic() > expiry:
        _api_key_cache.pop(key_hash, None)
        return False, None
    _api_key_cache.move_to_end(key_hash)
    return True, payload


def _set_api_key_cache(key_hash: str, payload: dict | None, expires_at_ts: float | None = None) -> None:
    """Write to the cache (with LRU eviction).

    The TTL of positive cache entries (payload not None) is capped by the key's actual expiry time, avoiding the
    security problem of an expired key still passing verification from the cache.

    写入缓存（含 LRU 淘汰）。

    正向缓存（payload 非 None）TTL 以 key 实际过期时间为上界，
    避免 key 过期后仍在缓存中通过验证的安全问题。
    """
    if len(_api_key_cache) >= _API_KEY_CACHE_MAX:
        # Evict the least recently used entry (LRU: head of the OrderedDict) / 淘汰最久未使用的条目（LRU：OrderedDict 头部）
        _api_key_cache.popitem(last=False)
    ttl = API_KEY_CACHE_TTL
    if payload is not None and expires_at_ts is not None:
        time_to_expiry = expires_at_ts - time.monotonic()
        if time_to_expiry <= 0:
            # Key has expired, write a negative cache entry / key 已过期，写入负缓存
            _api_key_cache[key_hash] = (None, time.monotonic() + API_KEY_CACHE_TTL)
            return
        ttl = min(ttl, time_to_expiry)
    _api_key_cache[key_hash] = (payload, time.monotonic() + ttl)


async def verify_api_key(token: str) -> dict | None:
    """Verify an API Key token; returns a payload dict or None (failed/expired/not found).

    Checks the cache first internally, then the database on a cache miss. After a successful DB lookup, last_used_at
    is updated (asynchronously in the background, not blocking the response).

    验证 API Key token，返回 payload dict 或 None（失败/过期/不存在）。

    内部先查缓存，缓存未命中再查数据库。
    查库成功后更新 last_used_at（后台异步，不阻塞响应）。
    """
    key_hash = hash_api_key(token)

    # Cache lookup / 缓存查询
    hit, cached_payload = _get_cached_api_key_payload(key_hash)
    if hit:
        return cached_payload

    # Database lookup / 数据库查询
    from lib.db import async_session_factory
    from lib.db.repositories.api_key_repository import ApiKeyRepository

    async with async_session_factory() as session, session.begin():
        repo = ApiKeyRepository(session)
        row = await repo.get_by_hash(key_hash)

    if row is None:
        _set_api_key_cache(key_hash, None)
        return None

    # Check expiry / 检查过期
    expires_at = row.get("expires_at")
    expires_at_monotonic: float | None = None
    if expires_at:
        from datetime import datetime

        try:
            exp_dt = expires_at
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=UTC)
            if datetime.now(UTC) >= exp_dt:
                _set_api_key_cache(key_hash, None)
                return None
            # Convert the expiry moment to a monotonic timestamp for computing the cache TTL cap / 将过期时刻转换为 monotonic 时间戳，供缓存 TTL 上界计算
            remaining_secs = (exp_dt - datetime.now(UTC)).total_seconds()
            expires_at_monotonic = time.monotonic() + remaining_secs
        except (ValueError, TypeError):
            logger.warning("Cannot parse the API key expires_at value; skipping the expiry check: %r", expires_at)

    payload = {"sub": f"apikey:{row['name']}", "via": "apikey"}
    _set_api_key_cache(key_hash, payload, expires_at_ts=expires_at_monotonic)

    # Update last_used_at asynchronously (non-blocking; keep a reference to prevent GC) / 异步更新 last_used_at（不阻塞，保存引用防止 GC）
    import asyncio

    async def _touch():
        try:
            async with async_session_factory() as s, s.begin():
                await ApiKeyRepository(s).touch_last_used(key_hash)
        except Exception:
            logger.exception("Failed to update API key last_used_at (non-fatal)")

    _touch_task = asyncio.create_task(_touch())
    _touch_task.add_done_callback(lambda _: None)  # suppress "never retrieved" warning

    return payload


def _verify_and_get_payload(token: str) -> dict:
    """Verify a JWT token synchronously and raise a 401 on failure. (Only used for the JWT path)

    同步验证 JWT token 并在失败时抛出 401 异常。（仅用于 JWT 路径）"""
    payload = verify_token(token)
    if payload is None:
        raise HTTPException(
            status_code=401,
            detail="Token is invalid or expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return payload


async def _verify_and_get_payload_async(token: str) -> dict:
    """Verify a token asynchronously, supporting both API Key (arc- prefix) and JWT modes.

    异步验证 token，支持 API Key（arc- 前缀）和 JWT 两种模式。"""
    if token.startswith(API_KEY_PREFIX):
        payload = await verify_api_key(token)
        if payload is None:
            raise HTTPException(
                status_code=401,
                detail="API key is invalid, expired or does not exist",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return payload
    # JWT path / JWT 路径
    return _verify_and_get_payload(token)


def _payload_to_user(payload: dict) -> CurrentUserInfo:
    """Convert a verified JWT/API-key payload to CurrentUserInfo."""
    from lib.db.base import DEFAULT_USER_ID

    sub = payload.get("sub", "")
    return CurrentUserInfo(id=DEFAULT_USER_ID, sub=sub, role="admin")


async def get_current_user(
    token: Annotated[str | None, Depends(oauth2_scheme_optional)] = None,
) -> CurrentUserInfo:
    """Standard authentication dependency, supporting JWT and API Key Bearer tokens.

    When ``AUTH_ENABLED=false`` the token is ignored and the anonymous admin is returned directly. When enabled, a
    missing token raises 401 (equivalent to the old oauth2_scheme auto_error behavior).

    标准认证依赖 — 支持 JWT 和 API Key Bearer token。

    ``AUTH_ENABLED=false`` 时无视 token，直接返回匿名 admin。
    启用时缺 token 抛 401（与旧 oauth2_scheme auto_error 行为等价）。
    """
    if not is_auth_enabled():
        return _anonymous_user()
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = await _verify_and_get_payload_async(token)
    return _payload_to_user(payload)


# Type aliases for FastAPI dependency injection
CurrentUser = Annotated[CurrentUserInfo, Depends(get_current_user)]

#: The sub of the token the embedded Agent uses to call the local service (see
#: ``server/agent_runtime/options_assembler.py``).
#: 内嵌 Agent 调用本地服务所用令牌的 sub（见 ``server/agent_runtime/options_assembler.py``）。
EMBEDDED_AGENT_SUB = "embedded-agent"


async def reject_embedded_agent(user: CurrentUser) -> None:
    """Irreversible operations belong only to the creator: reject the embedded Agent's token, so the Agent cannot get
    around this even by calling HTTP directly from the sandbox.

    When auth is off, every request is the same anonymous user and callers are indistinguishable, so this check
    stops working, the same as the other identity restrictions.

    不可恢复的操作只属于创作者：拒绝内嵌 Agent 的令牌，Agent 在沙箱里直接调 HTTP 也绕不过。

    鉴权关闭时所有请求都是同一个匿名用户、调用方不可区分，这道检查随之失效，与其余身份限制相同。
    """
    if user.sub == EMBEDDED_AGENT_SUB:
        raise ApiError("creator_only_operation", status_code=403)
