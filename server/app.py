"""
Video project management WebUI - FastAPI main application

How to start:
    cd ArcReel
    uv run uvicorn server.app:app --reload --reload-dir server --reload-dir lib --port 1241

Note: --reload-dir must be used to limit the watched directories, otherwise watchfiles scans over a hundred thousand
      files in node_modules / .venv / .git / .worktrees etc., at 50%+ of one CPU core.

On native Windows do not add --reload: when uvicorn enables reload on Windows it switches to SelectorEventLoop,
which does not support subprocesses, so the built-in Agent cannot launch Claude Code. Use instead:
    uv run uvicorn server.app:app --port 1241

You can also use ``uv run python -m server.app``: the listen address comes from LISTEN_HOST / LISTEN_PORT; on
Windows reload is automatically off, on other platforms reload is on and only server and lib are watched.


    cd ArcReel
    uv run uvicorn server.app:app --reload --reload-dir server --reload-dir lib --port 1241


    uv run uvicorn server.app:app --port 1241
"""

import asyncio
import logging
import os
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.datastructures import Headers
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipResponder, IdentityResponder
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lib import PROJECT_ROOT
from lib.agent.agent_session_store import default_sdk_config_dir, session_store_enabled
from lib.agent.agent_session_store.import_local import migrate_local_transcripts_to_store
from lib.agent.agent_session_store.key_alignment import align_session_keys
from lib.agent.agent_session_store.store import DbSessionStore
from lib.asset_library.ingest import start_asset_ingest, stop_asset_ingest
from lib.catalog.official_sync import start_official_sync, stop_official_sync
from lib.config.env_keys import PROVIDER_SECRET_KEYS
from lib.db import async_session_factory, close_db, init_db
from lib.generation.generation_worker import GenerationWorker
from lib.infra.data_root_layout import DataRootLayout, list_project_dirs
from lib.infra.data_root_layout_migration import migrate_data_root_layout
from lib.infra.env_init import warn_if_env_diverges_from_file
from lib.infra.ffmpeg import log_ffmpeg_status
from lib.infra.httpx_shared import get_http_client, shutdown_http_client, startup_http_client
from lib.infra.logging_config import (
    attach_file_handler,
    migrate_legacy_log_dir,
    setup_logging,
    warn_if_log_dir_env_set,
)
from lib.infra.loop_stall_probe import start_loop_stall_probe, stop_loop_stall_probe
from lib.infra.path_safety import try_safe_join
from lib.material.maintenance import start_material_maintenance
from lib.project.project_migrations import cleanup_stale_backups, run_project_migrations
from lib.script.source_loader.migration import migrate_project_source_encoding, migrate_project_source_encoding_once
from server.auth import ensure_auth_password, ensure_token_secret, get_current_user, warn_if_auth_disabled
from server.client_identity import request_client
from server.cors_config import resolve_cors_policy
from server.dependencies import project_reads, require_project_migration_ok, require_valid_project_name
from server.engine_token import EngineTokenMiddleware
from server.error_handlers import ERROR_RESPONSES, register_error_handlers
from server.perf_timing import ServerTimingMiddleware
from server.prompt_language import PromptLanguageMiddleware
from server.remote_mcp import mount_remote_mcp, remote_mcp_host
from server.routers import (
    activity,
    ad_script,
    agent_config,
    agent_llm,
    agent_memory,
    api_keys,
    asset_library,
    asset_sheets,
    assets,
    assistant,
    batches,
    catalog,
    characters,
    cost_estimation,
    custom_endpoints,
    custom_providers,
    derivative_uploads,
    diagnostics,
    edit_timelines,
    editor_text_templates,
    end_frames,
    episode_management,
    episode_planning,
    episodes_view,
    file_view,
    files,
    generate,
    generations,
    grids,
    market,
    market_submissions,
    object_storage,
    official_service,
    onboarding,
    presentations,
    products,
    project_events,
    project_migration,
    project_reads as project_reads_router,  # not server.dependencies.project_reads (v0.38)
    project_trash,
    projects,
    prompt_authoring,
    prompt_overrides,
    prompt_templates,
    props,
    provider_asset_links,
    provider_models,
    providers,
    reference_videos,
    scenes,
    script_plan,
    script_review,
    shot_uploads,
    storyboard_batches,
    system,
    system_config,
    tasks,
    usage,
    user_options,
    versions,
)
from server.routers import auth as auth_router
from server.services.project.coalesce import RequestCoalescer, application_reads
from server.services.project.episode_id_records import recorded_episode_ids_on
from server.services.project.project_events import ProjectEventService
from server.services.tasks.generation_context import invalidate_backend_cache
from server.services.tasks.generation_tasks import execute_generation_task
from server.services.tasks.resume_executor import execute_resume_video_task
from server.shutdown import ShutdownController


def assert_no_provider_secrets_in_environ() -> None:
    """The parent process must not hold any provider secret; violating this fails fast.

    Bash sandbox subprocesses inherit the parent env via fork, so the parent process must move all provider secrets
    offline into the DB, and the SDK's options.env injects them into the subprocess explicitly.
    """
    leaked = sorted(k for k in PROVIDER_SECRET_KEYS if os.environ.get(k))
    if leaked:
        raise RuntimeError(
            f"SECURITY: parent process os.environ holds provider secrets: {leaked}. "
            "Enter them on the WebUI system config page and remove those entries from env / .env."
        )


_APPARMOR_USERNS_SYSCTL = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_UNPRIV_USERNS_SYSCTL = Path("/proc/sys/kernel/unprivileged_userns_clone")
_MAX_USER_NS_SYSCTL = Path("/proc/sys/user/max_user_namespaces")


def _read_sysctl(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _diagnose_bwrap_failure() -> str:
    """Give the precise fix path for a bwrap failure based on the host sysctl state.

    procfs is shared with the host, so host sysctl values are readable inside containers too, and this diagnosis
    works both inside and outside docker. Priority: Ubuntu 24.04 AppArmor restriction > traditional
    unprivileged_userns_clone > max_user_namespaces > fallback container config.
    """
    parts: list[str] = []

    apparmor_userns = _read_sysctl(_APPARMOR_USERNS_SYSCTL)
    if apparmor_userns == "1":
        parts.append(
            "Detected Ubuntu 24.04+ AppArmor restriction (root cause):\n"
            "  /proc/sys/kernel/apparmor_restrict_unprivileged_userns = 1\n"
            "  Blocks ALL unprivileged user namespaces. `apparmor:unconfined`\n"
            "  in docker compose does NOT bypass this — it is a global LSM\n"
            "  switch, not a per-process profile.\n"
            "  Fix on HOST (not inside the container):\n"
            "    sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0\n"
            '    echo "kernel.apparmor_restrict_unprivileged_userns=0" '
            "| sudo tee /etc/sysctl.d/60-arcreel-bwrap.conf"
        )

    userns_clone = _read_sysctl(_UNPRIV_USERNS_SYSCTL)
    if userns_clone == "0":
        parts.append(
            "Unprivileged user namespaces disabled on host:\n"
            "  /proc/sys/kernel/unprivileged_userns_clone = 0\n"
            "  Fix on HOST: sudo sysctl -w kernel.unprivileged_userns_clone=1"
        )

    max_userns = _read_sysctl(_MAX_USER_NS_SYSCTL)
    if max_userns == "0":
        parts.append(
            "User namespace count limit set to 0 on host:\n"
            "  /proc/sys/user/max_user_namespaces = 0\n"
            "  Fix on HOST: sudo sysctl -w user.max_user_namespaces=15000"
        )

    if not parts:
        parts.append(
            "Container likely missing security relaxation. docker compose:\n"
            "  security_opt:\n"
            "    - seccomp:unconfined\n"
            "    - apparmor:unconfined\n"
            "  cap_add:\n"
            "    - NET_ADMIN"
        )

    return "\n".join(parts)


def check_sandbox_available(
    *,
    platform_system: Callable[[], str] | None = None,
    executable_which: Callable[[str], str | None] | None = None,
    subprocess_run: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
) -> bool:
    """Detect sandbox tool availability at startup.

    Returning ``True`` means the sandbox is available and must be enabled; returning ``False`` means the SDK does
    not support the current platform (Windows only; official platform constraints at
    https://code.claude.com/docs/en/sandboxing#platform-and-tool-compatibility): the server can still start but with
    the sandbox off, and the Bash tool falls back to the code allowlist
    ``AgentAccessPolicy.WINDOWS_BASH_PREFIX_WHITELIST``. Missing tools on macOS / Linux still fail hard (no
    degradation allowed on supported platforms).
    """
    system = (platform_system or platform.system)()
    which = executable_which or shutil.which
    run = subprocess_run or subprocess.run
    if system == "Darwin":
        if which("sandbox-exec") is None:
            raise RuntimeError(
                "SANDBOX_UNAVAILABLE on macOS\n"
                "  sandbox-exec: not found in PATH (should be system-installed)\n"
                "Required for ArcReel agent runtime."
            )
        return True
    if system == "Linux":
        # Linux dependencies per https://code.claude.com/docs/en/sandboxing#set-up-linux-and-wsl2: both must be
        # installed (bwrap for process/file isolation, socat for network proxy forwarding).
        missing = [name for name in ("bwrap", "socat") if which(name) is None]
        if missing:
            raise RuntimeError(
                "SANDBOX_UNAVAILABLE on linux\n"
                f"  missing in PATH: {', '.join(missing)}\n"
                "Required for ArcReel agent runtime. Install:\n"
                "  Ubuntu/Debian: sudo apt install bubblewrap socat\n"
                "  Fedora:        sudo dnf install bubblewrap socat\n"
                "  Arch:          sudo pacman -S bubblewrap socat"
            )
        # bwrap being installed does not mean it can run. Two common failures:
        # 1) Creating a user namespace is denied: blocked by seccomp / apparmor / sysctl
        # 2) Loopback config inside a new net namespace is denied: the container lacks CAP_NET_ADMIN
        # Do a trial run with unshare arguments close to the SDK's actual call, catching it at startup, so the Agent
        # does not fail mysteriously on its first Bash call.
        #    → "No permissions to create new namespace"
        #    → "loopback: Failed RTM_NEWADDR: Operation not permitted"
        probe_cmd = [
            "bwrap",
            "--unshare-user",
            "--unshare-net",
            "--unshare-pid",
            "--ro-bind",
            "/",
            "/",
            "/bin/true",
        ]
        try:
            probe = run(probe_cmd, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(
                "SANDBOX_BWRAP_BROKEN on Linux\n"
                f"  bwrap probe failed to execute: {exc}\n"
                "Required for ArcReel agent runtime."
            ) from exc
        if probe.returncode != 0:
            stderr = probe.stderr.decode("utf-8", errors="replace").strip() or "(no stderr)"
            raise RuntimeError(
                "SANDBOX_BWRAP_BROKEN on Linux\n"
                f"  bwrap installed but cannot run: {stderr}\n"
                f"{_diagnose_bwrap_failure()}"
            )
        return True
    logger.warning(
        "SANDBOX_UNSUPPORTED on %s — server starts with sandbox=disabled, the Bash tool is checked against the "
        "Agent access policy. "
        "macOS / Linux / Docker is recommended for production; Windows users should use WSL2.",
        system,
    )
    return False


_DOCKERENV_PATH = Path("/.dockerenv")
_CGROUP_PATH = Path("/proc/1/cgroup")


def detect_docker_environment(
    *,
    dockerenv_path: Path | None = None,
    cgroup_path: Path | None = None,
) -> bool:
    """Detect once at startup whether we are inside a Docker / Podman container.

    Used to decide whether to enable ``SandboxSettings.enableWeakerNestedSandbox``.
    """
    docker_marker = dockerenv_path or _DOCKERENV_PATH
    cgroup = cgroup_path or _CGROUP_PATH
    if docker_marker.exists():
        return True
    try:
        content = cgroup.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "docker" in content or "podman" in content


# Initialize logging: at module import only attach the stream handler. The file handler is deferred to lifespan, which
# must first run migrate_legacy_log_dir() to move old logs from the code directory into the data root; otherwise the
# handler would first open a log file with the same name in the new location and the old file could not be moved over.
# This also avoids side effects on the real file system when pytest imports server.app during collection.
setup_logging(file=False)
logger = logging.getLogger(__name__)


def _log_profile_sync_outcome(stats: dict, *, log: logging.Logger = logger) -> None:
    """Decide between info and warning from the stats returned by ``sync_all_agent_profiles``.

    ``stats["aborted"]`` is a bool, and bool is a subclass of int -- a naive ``isinstance(v, int) and v > 0`` would
    treat ``aborted=True`` as a positive "materialization done" signal, the opposite of the real state. Handle the
    abort signal separately first, then use ``type(v) is int`` (strict type equality) to count only real integer
    counts.
    """
    if stats.get("aborted"):
        log.warning("agent_runtime profile materialization aborted: %s", stats)
        return
    if any(type(v) is int and v > 0 for v in stats.values()):
        log.info("agent_runtime profile materialization complete: %s", stats)


async def _migrate_source_encoding_on_startup(
    projects_dir: Path,
    *,
    migrate_source_encoding: Callable[[Path], Any] | None = None,
) -> dict[str, dict]:
    """Run the idempotent encoding migration on each project. Failures are caught and logged and do not block startup."""
    summary: dict[str, dict] = {}
    migrate = migrate_source_encoding or migrate_project_source_encoding
    # one-off existence check at startup, local metadata
    if not projects_dir.exists():  # noqa: ASYNC240 -- 启动期一次性存在性检查，本地元数据
        return summary

    for project_dir in list_project_dirs(projects_dir):
        summary[project_dir.name] = await asyncio.to_thread(
            migrate_project_source_encoding_once, project_dir, migrate=migrate
        )
    return summary


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Application lifespan management"""
    shutdown = ShutdownController()
    app.state.shutdown_controller = shutdown
    reads = RequestCoalescer(asyncio.get_running_loop())
    app.state.project_reads = reads
    token = application_reads.set(reads)
    try:
        with shutdown.capture_signals():
            async with _running_app(app, shutdown):
                try:
                    yield
                finally:
                    await reads.close()
    finally:
        application_reads.reset(token)
        del app.state.project_reads


@asynccontextmanager
async def _running_app(app: FastAPI, shutdown: ShutdownController) -> AsyncGenerator[None]:
    # Startup
    # Security red-line checks: first sanitize the parent process env, then sandbox tool availability, then docker
    # detection
    # Startup
    assert_no_provider_secrets_in_environ()
    sandbox_enabled = check_sandbox_available()
    # detect_docker_environment only makes sense on platforms where the sandbox is available (Linux path probing);
    # skipped on the Windows fallback to avoid pointless file system calls.
    is_docker = detect_docker_environment() if sandbox_enabled else False
    logger.info("Sandbox runtime: enabled=%s docker=%s", sandbox_enabled, is_docker)

    app.state.in_docker = is_docker
    app.state.sandbox_enabled = sandbox_enabled

    # Self-check the bundled ffmpeg once, caching the verdict in the process; unavailability does not block startup.
    await asyncio.to_thread(log_ffmpeg_status)

    if os.environ.get("ARCREEL_SKIP_LEGACY_LOG_MIGRATION") != "1":
        # Log file persistence: first move old logs from the code directory into the data root, then attach the file
        # handler. Order matters -- the handler creates arcreel.log in the new location, and attaching it early would
        # leave the old same-named file behind due to the conflict.
        await asyncio.to_thread(migrate_legacy_log_dir)
    attach_file_handler()
    warn_if_log_dir_env_set()
    warn_if_env_diverges_from_file()

    ensure_auth_password()
    warn_if_auth_disabled()

    # Run Alembic migrations (auto-creates tables on first start)
    await init_db()

    # Data root layout migration: after attaching the file log handler (the migration writes to the log) and Alembic
    # (steps rewrite the DB), and before every step that iterates projects -- those steps find projects by the current
    # layout and must not run on a half-migrated data root. Failure aborts startup.
    layout = DataRootLayout.current()
    await migrate_data_root_layout(
        layout.root,
        session_factory=async_session_factory,
        sdk_config_dir=default_sdk_config_dir(),
    )
    # The signing key may live under runtime/ in the data root and must be resolved after the layout migration: a
    # project named runtime in the old layout is moved into projects/, and a key file written earlier would go into
    # the project directory with it.
    await asyncio.to_thread(ensure_token_secret)

    # Source file encoding migration (idempotent; failure does not block startup). Runs before the schema migration:
    # all sources are first converted to UTF-8, so every chain that reads sources as UTF-8 afterwards (episode
    # planning, derived file reconciliation) gets uniform input.
    source_migration_summary = await _migrate_source_encoding_on_startup(layout.projects_dir)
    migrated_total = sum(len(s.get("migrated") or []) for s in source_migration_summary.values())
    failed_total = sum(len(s.get("failed") or []) for s in source_migration_summary.values())
    if migrated_total or failed_total:
        logger.info(
            "Source file encoding migration complete: migrated=%d failed=%d projects=%d",
            migrated_total,
            failed_total,
            len(source_migration_summary),
        )

    try:
        from lib.catalog.official_sync import load_synced_data

        async with async_session_factory() as session:
            await load_synced_data(session)
    except Exception:
        logger.exception("loading synced catalog data failed (non-fatal)")

    try:
        from lib.catalog.user_entries import reload_user_entries

        async with async_session_factory() as session:
            await reload_user_entries(session)
    except Exception:
        logger.exception("loading user-modified catalog entries failed (non-fatal)")

    try:
        from server.routers.provider_models import reload_user_added_models

        async with async_session_factory() as session:
            await reload_user_added_models(session)
    except Exception:
        logger.exception("loading user-added built-in provider models failed (non-fatal)")

    from lib.config import pre_upgrade_recommendations
    from lib.project.project_migrations.v19_to_v20_bare_provider_models import install_bare_provider_models

    async with async_session_factory() as session:
        pre_upgrade = await pre_upgrade_recommendations.capture(session)
    install_bare_provider_models(pre_upgrade.model)

    # Run any pending project.json schema migrations (file-based).
    # Both calls are synchronous filesystem walks — offload to a worker thread
    # so they don't block the event loop during uvicorn startup.
    migration_summary = await asyncio.to_thread(
        run_project_migrations,
        layout.projects_dir,
        recorded_episode_ids=recorded_episode_ids_on(asyncio.get_running_loop()),
    )
    if migration_summary.migrated or migration_summary.failed:
        logger.info(
            "Project migrations: migrated=%s skipped=%d failed=%s",
            migration_summary.migrated,
            len(migration_summary.skipped),
            migration_summary.failed,
        )
    await asyncio.to_thread(cleanup_stale_backups, layout.projects_dir, 7)

    # Session store key alignment (idempotent; failure does not block startup): after the data root moves to a new
    # absolute path, the sessions' Agent context moves under keys derived from the current project directory. After
    # the data root layout migration: the layout migration moves old-layout keys to directories under projects/, and
    # only then are they recomputed here by the current layout. Before the local transcript import: the import lists
    # local sessions by the current key and checks whether they were already imported by the current key; with
    # unaligned keys it would import another copy under the new key, leaving records for the same session under two
    # keys, and alignment would no longer change it.
    try:
        await align_session_keys(
            async_session_factory,
            projects_dir=layout.projects_dir,
            sdk_config_dir=default_sdk_config_dir(),
            store_enabled=session_store_enabled(),
        )
    except Exception:
        logger.exception("Session store key alignment failed (does not block startup)")

    # Migrate any pre-existing local SDK jsonl transcripts into the DbSessionStore.
    # Runs once (marker-gated); failures are non-fatal and logged.
    if session_store_enabled():
        try:
            store = DbSessionStore(async_session_factory)
            await migrate_local_transcripts_to_store(store, data_root=layout.root)
        except Exception:
            logger.exception("session-store transcript migration failed (non-fatal)")

    # Migrate legacy .system_config.json → DB (no-op if file doesn't exist or already migrated)
    try:
        from lib.config.migration import migrate_json_to_db

        async with async_session_factory() as session:
            await migrate_json_to_db(session, layout.root)
    except Exception as exc:
        logger.warning("JSON→DB config migration failed (non-fatal): %s", exc)

    # Old task-level text backend keys → tier keys (docs/adr/0051). Placed after the JSON→DB migration: same-named
    # keys in old JSON that landed in the DB via the catch-all can also be absorbed by this migration
    try:
        from lib.config.migration import migrate_text_tier_settings

        async with async_session_factory() as session:
            await migrate_text_tier_settings(session)
    except Exception as exc:
        logger.warning("text tier settings migration failed (non-fatal): %s", exc)

    # Rewrite renamed models in settings to their successor models (retired model mapping). Placed after the tier
    # migration: old task-level keys absorbed into tier keys are rewritten too
    try:
        from lib.config.recommended_models import freeze_effective_defaults

        async with async_session_factory() as session:
            await freeze_effective_defaults(session)
    except Exception:
        logger.exception("freezing effective default models failed (non-fatal)")

    try:
        from lib.market.sources import seed_official_source

        async with async_session_factory() as session:
            await seed_official_source(session)
    except Exception as exc:
        logger.warning("official market source seed failed (non-fatal): %s", exc)

    # Materialize agent_runtime_profile into existing projects (file I/O → worker thread)
    from lib.project.project_manager import get_project_manager

    _pm = get_project_manager()
    _profile_sync_stats = await asyncio.to_thread(_pm.sync_all_agent_profiles)
    _log_profile_sync_outcome(_profile_sync_stats)

    await startup_http_client()

    # Initialize async services
    await assistant.assistant_service.startup(in_docker=is_docker, sandbox_enabled=sandbox_enabled)
    session_manager = assistant.assistant_service.session_manager
    session_manager.reset_streams()
    session_manager.start_patrol()

    logger.info("Starting GenerationWorker...")
    worker = create_generation_worker()
    app.state.generation_worker = worker
    from server.services.tasks.worker_runtime import register_active_generation_worker

    register_active_generation_worker(worker)
    shutdown.on_shutdown(worker.stop_admission)
    shutdown.on_shutdown(session_manager.stop_streams)
    await worker.start()
    logger.info("GenerationWorker started")

    logger.info("Starting ProjectEventService...")
    project_event_service = ProjectEventService(PROJECT_ROOT, data_root=layout.root)
    app.state.project_event_service = project_event_service
    shutdown.on_shutdown(project_event_service.stop_streams)
    worker.text_progress.publish = project_event_service.publish_task_progress
    await project_event_service.start()
    logger.info("ProjectEventService started")
    assistant.assistant_service.session_manager.set_autonomous_turn_listener(
        project_event_service.publish_assistant_session_resumed
    )

    # The stall probe goes after the startup steps: synchronous startup work such as migrations does not count as an
    # online stall, avoiding false alarms.
    stall_probe = start_loop_stall_probe()
    catalog_sync = start_catalog_sync(async_session_factory)
    # Expiry cleanup of the project trash and deleted projects: once at startup, then periodically; cancelled on app
    # shutdown
    from server.services.project.trash_expiry import start_trash_expiry, stop_trash_expiry

    trash_expiry = start_trash_expiry(layout)
    asset_ingest = start_asset_ingest(async_session_factory)
    material_maintenance = start_material_maintenance(
        async_session_factory, layout.projects_dir, layout.deleted_projects_dir, data_root=layout.root
    )
    # Pre-generation of stream segments for the edit view: scan every timeline once a minute and fill missing segments
    # at idle priority; cancelled on app shutdown
    from lib.project.project_manager import get_project_manager
    from server.services.presentation.timeline_stream import start_stream_prebuild, stop_stream_prebuild

    stream_prebuild = start_stream_prebuild(get_project_manager())
    # YouReel: give freed memory back to the system every few minutes (glibc malloc_trim; off with
    # ARCREEL_MALLOC_TRIM_INTERVAL=0); cancelled on app shutdown
    from server.services.memory_trim import start_memory_trim, stop_memory_trim

    memory_trim = start_memory_trim()
    try:
        async with remote_mcp_host.run():
            yield
    finally:
        await material_maintenance.stop()
        await stop_asset_ingest(asset_ingest)
        await stop_memory_trim(memory_trim)
        await stop_stream_prebuild(stream_prebuild)
        await stop_trash_expiry(trash_expiry)
        await stop_official_sync(catalog_sync)
        # Also stop the probe on runtime exceptions or when shutdown is cancelled, so the shutdown phase is not
        # misreported as a stall.
        await stop_loop_stall_probe(stall_probe)

        # Shutdown
        assistant.assistant_service.session_manager.set_autonomous_turn_listener(None)
        logger.info("Stopping ProjectEventService...")
        await project_event_service.shutdown()
        logger.info("ProjectEventService stopped")

        logger.info("Stopping Agent sessions and GenerationWorker...")
        results = await asyncio.gather(
            assistant.assistant_service.shutdown(),
            worker.stop(),
            return_exceptions=True,
        )
        register_active_generation_worker(None)

        # Test-connection runs cannot resume: dying with the event loop would leave the ledger's pending rows forever, so
        # settle them via the cancel path before shutdown.
        from lib.custom_provider.endpoint_test import shutdown_trial_runs

        await shutdown_trial_runs()
        await shutdown_http_client()
        await close_db()

        errors = [result for result in results if isinstance(result, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Agent session and generation worker shutdown failed", errors)


app = FastAPI(
    title="YouReel",
    description="Web workspace for AI video production",
    version="1.0.0",
    lifespan=lifespan,
    # YouReel (G3): X-Client is validated and scoped once per request (server/client_identity.py) / 每个请求校验并设定 X-Client
    dependencies=[Depends(require_valid_project_name), Depends(request_client)],
    # YouReel (G4): document the shared error body on every operation / 在每个操作上记录共用的错误体
    responses=ERROR_RESPONSES,
)

# CORS config (env-driven, parsed in server/cors_config.py; the remote MCP mount shares the same allowlist). Must be
# computed before register_error_handlers(app): the 500 for unexpected exceptions is sent by the ServerErrorMiddleware
# fallback, bypassing CORSMiddleware (see server/error_handlers.py::_cors_headers_for), and the handler needs this
# config to add the CORS headers by hand.
_allow_origins, _allow_credentials = resolve_cors_policy()

# App-level exception handlers: the single point for the exception → status code → detail mapping (see
# server/error_handlers.py)
register_error_handlers(app, cors_allow_origins=_allow_origins, cors_allow_credentials=_allow_credentials)

# Engine token (env ENGINE_PROXY_TOKEN; off when unset): for reverse-proxy deployments with login off, every request
# must carry X-Engine-Token (server/engine_token.py). Added before CORSMiddleware so it sits inside it: preflights are
# answered by CORS first, and 401 answers still get CORS headers.
app.add_middleware(EngineTokenMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# YouReel: slow / very large answers are recorded as server_slow in Settings → Options → Diagnostics
# (server/perf_timing.py; thresholds from DIAGNOSTICS_SERVER_SLOW_* env, off with DIAGNOSTICS_SERVER_SLOW=0). Outside
# CORS and the engine token, so it times what the client waits for.
app.add_middleware(ServerTimingMiddleware)

# YouReel: the prompt template language per request (header X-Prompt-Template-Lang / ?prompt_lang=, zh by default;
# server/prompt_language.py), so zh and en prompts can be compared without a restart.
app.add_middleware(PromptLanguageMiddleware)


def _resolve_listen_addr() -> tuple[str, int]:
    """Parse ``LISTEN_HOST`` / ``LISTEN_PORT``, shared by the ``__main__`` block and tests.

    **Scope**: only takes effect when run directly via ``python server/app.py`` (going through ``__main__`` below).
    When started with a standard ASGI CLI like ``uvicorn server.app:app``, the listen address is decided by the
    uvicorn process's own ``--host`` / ``--port`` arguments and this function plays no part -- an ASGI app module
    cannot go back and change the uvicorn process's binding at import time. Deployments such as Docker and systemd
    must pass host/port explicitly as uvicorn CLI arguments.

    The truthy default (``or``) is a fallback that covers a ``.env`` mistakenly set to an empty value (such as
    ``LISTEN_PORT=``).
    """
    host = os.environ.get("LISTEN_HOST") or "0.0.0.0"
    port = int(os.environ.get("LISTEN_PORT") or "1241")
    return host, port


# The frontend polls the endpoints below every 3s for task status; in steady state, successful responses would drown
# out real errors/slow requests, so 2xx + fast responses are lowered to DEBUG, while errors/slow responses still go to
# INFO for observability.
_QUIET_POLL_ENDPOINTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/tasks"),
        ("GET", "/api/v1/tasks/stats"),
    }
)
_QUIET_SLOW_THRESHOLD_MS = 500.0


@app.middleware("http")
async def request_logging_middleware(
    request: Request, call_next, *, quiet_slow_threshold_ms: float = _QUIET_SLOW_THRESHOLD_MS
):
    token = application_reads.set(await project_reads(request))
    start = time.perf_counter()
    path = request.url.path
    _skip_log = path.startswith("/assets") or path == "/health"
    try:
        response: Response = await call_next(request)
    except Exception:
        if not _skip_log:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.exception(
                "%s %s 500 %.0fms (unhandled)",
                request.method,
                path,
                elapsed_ms,
            )
        raise
    finally:
        application_reads.reset(token)
    if not _skip_log:
        elapsed_ms = (time.perf_counter() - start) * 1000
        is_quiet = (
            (request.method, path) in _QUIET_POLL_ENDPOINTS
            and response.status_code < 400
            and elapsed_ms < quiet_slow_threshold_ms
        )
        log = logger.debug if is_quiet else logger.info
        log(
            "%s %s %d %.0fms",
            request.method,
            path,
            response.status_code,
            elapsed_ms,
        )
    return response


# Register API routes
#
# This block is the single source of truth for auth requirements: routers with dependencies require a Bearer token;
# CurrentUser in an endpoint signature only means "the handler needs the user object" and does not carry
# authorization. The two groups without the dependency are explained separately, see the group comments below.
#
app.include_router(projects.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Projects"])
app.include_router(characters.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Characters"])
app.include_router(scenes.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Scenes"])
app.include_router(props.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Props"])
app.include_router(products.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Products"])
app.include_router(presentations.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Presentations"])
app.include_router(
    edit_timelines.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Edit timelines"]
)
app.include_router(files.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Files"])
app.include_router(
    file_view.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["File view"],
)
app.include_router(
    project_trash.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Project trash"],
)
app.include_router(episodes_view.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Episodes view"])
app.include_router(
    episode_management.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Episode management"]
)
app.include_router(
    generate.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Generation"],
)
app.include_router(
    storyboard_batches.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Generation"],
)
app.include_router(
    asset_sheets.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Asset sheets"],
)
app.include_router(
    script_review.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Content review"],
)
app.include_router(
    prompt_authoring.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Prompt authoring"],
)
app.include_router(
    episode_planning.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Episode planning"],
)
app.include_router(
    script_plan.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Script planning"],
)
app.include_router(
    ad_script.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Ad / short scripts"],
)
app.include_router(
    shot_uploads.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Shot uploads"],
)
app.include_router(
    derivative_uploads.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Derivative sheet uploads"],
)
app.include_router(
    end_frames.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Shot end frames"],
)
app.include_router(
    project_migration.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Project migration"]
)
app.include_router(versions.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Versions"])
app.include_router(usage.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Usage"])
app.include_router(auth_router.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Auth"])
app.include_router(
    assistant.router,
    prefix="/api/v1/projects/{project_name}/assistant",
    dependencies=[Depends(get_current_user)],
    tags=["Agent sessions"],
)
app.include_router(
    project_events.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Project events"]
)
app.include_router(
    project_reads_router.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Projects"]
)
app.include_router(tasks.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Task queue"])
app.include_router(
    batches.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Generation batches"]
)
app.include_router(
    generations.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Generation records"]
)
app.include_router(providers.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Providers"])
app.include_router(
    provider_models.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Providers"]
)
app.include_router(catalog.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Model catalog"])
app.include_router(object_storage.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Object storage"])
app.include_router(
    asset_library.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Provider asset library"]
)
app.include_router(
    provider_asset_links.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Provider asset library"]
)
app.include_router(system_config.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["System config"])
app.include_router(system.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["System"])
app.include_router(api_keys.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["API keys"])
app.include_router(agent_config.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Agent config"])
# The studio agent's model for the editor's AI chat (OpenReel next to the studio)
app.include_router(agent_llm.router, prefix="/api/v1", dependencies=[Depends(get_current_user)])
app.include_router(activity.router, prefix="/api/v1", dependencies=[Depends(get_current_user)])
# YouReel: errors the studio's browser UI reports (Settings → Options → Diagnostics)
app.include_router(
    diagnostics.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Diagnostics"]
)
app.include_router(
    custom_providers.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Custom providers"]
)
app.include_router(
    custom_endpoints.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Custom endpoints"]
)
app.include_router(market.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Market"])
app.include_router(market_submissions.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Market"])
app.include_router(
    official_service.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Official service"]
)
app.include_router(
    cost_estimation.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Cost estimation"]
)
app.include_router(
    grids.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Grid storyboards"],
)
app.include_router(
    reference_videos.router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Reference video"],
)
app.include_router(assets.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Global asset library"])
app.include_router(
    agent_memory.user_router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Agent memory"]
)
app.include_router(
    agent_memory.project_router,
    prefix="/api/v1",
    dependencies=[Depends(get_current_user), Depends(require_project_migration_ok)],
    tags=["Agent memory"],
)
app.include_router(onboarding.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Onboarding"])
app.include_router(user_options.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["User options"])
app.include_router(editor_text_templates.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["User options"])
app.include_router(
    prompt_templates.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Prompt templates"]
)
# YouReel: prompt template overrides pushed from Director's admin (PROMPT-TEMPLATE-EDITOR.md)
app.include_router(
    prompt_overrides.router, prefix="/api/v1", dependencies=[Depends(get_current_user)], tags=["Prompt templates"]
)

# Public endpoints: reachable anonymously. The login entry is the prerequisite for getting a token, and static media
# is loaded via <img src> / <video src>.
app.include_router(auth_router.public_router, prefix="/api/v1", tags=["Auth"])
app.include_router(files.public_router, prefix="/api/v1", tags=["Files"])

# Self-authenticating endpoints: native browser download navigation cannot carry an Authorization header, so the
# endpoint checks a short-lived download token via verify_download_token (see docs/adr/0071).
app.include_router(projects.self_auth_router, prefix="/api/v1", tags=["Projects"])
app.include_router(edit_timelines.self_auth_router, prefix="/api/v1", tags=["Edit timelines"])


mount_remote_mcp(app, remote_mcp_host)


def create_generation_worker() -> GenerationWorker:
    return GenerationWorker(executor=execute_generation_task, resume_executor=execute_resume_video_task)


def start_catalog_sync(
    session_factory: async_sessionmaker[AsyncSession],
    http_client: Callable[[], httpx.AsyncClient] = get_http_client,
) -> asyncio.Task[None] | None:
    """启动模型目录的官方同步；装入新数据后清 backend 实例缓存并重载 worker 容量。

    自定义供应商的 backend 在构造时由目录注入画质可选值、参考图上限与能力，内置视频 backend 绑定构造时的条目，
    都随实例缓存；设置接口与费用预估每次现读目录。不清缓存的话，同步后执行与预估会用两份不同的数据。
    """

    async def on_applied() -> None:
        invalidate_backend_cache()
        worker = getattr(app.state, "generation_worker", None)
        if worker is not None:
            await worker.reload_limits()

    return start_official_sync(session_factory, http_client, on_applied=on_applied)


@app.get("/health")
async def health_check():
    """Health check; commit is the commit sha injected when the image is built, null when run from source."""
    return {
        "status": "ok",
        "message": "YouReel is running",
        "commit": os.environ.get("ARCREEL_BUILD_COMMIT") or None,
    }


@app.get("/agent-installation-guide.md", include_in_schema=False)
async def serve_agent_installation_guide(request: Request) -> Response:
    """动态渲染 Agent 安装指引，将 {{BASE_URL}} 替换为实际服务地址（无需认证）。"""
    from fastapi.responses import PlainTextResponse

    template_path = PROJECT_ROOT / "public" / "agent-installation-guide.md"

    def _read() -> tuple[bool, str]:
        if not template_path.exists():
            return False, ""
        return True, template_path.read_text(encoding="utf-8")

    exists, template = await asyncio.to_thread(_read)
    if not exists:
        return PlainTextResponse("Agent install guide not found", status_code=404)

    # Infer the base URL from the request; only trust x-forwarded-proto (standard reverse proxy header); host uses the
    # connection's actual target address and does not accept x-forwarded-host, which users can forge.
    forwarded_proto = request.headers.get("x-forwarded-proto")
    scheme = forwarded_proto or request.url.scheme or "http"
    host = request.url.netloc
    base_url = f"{scheme}://{host}"

    content = template.replace("{{BASE_URL}}", base_url)
    return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")


#: Resource directory with content hashes in the frontend build output (Vite's default assetsDir). File names change
#: with content, so they can be cached forever; files from public/ at the dist root (favicon, style-thumbnails, etc.)
#: carry no hash and are not included.
_HASHED_FRONTEND_ASSETS_PREFIX = "/assets/"
_SPA_SHELL_CACHE_CONTROL = "no-store, no-cache, must-revalidate, max-age=0"
_HASHED_ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"


class FrontendCacheHeadersMiddleware:
    """Cache headers for the frontend build output.

    - The SPA entry HTML shell must not be cached by the browser: this covers the response trait (text/html) shared
      by both paths, spa_deep_link and the app.frontend native fallback; otherwise after a redeploy the browser may
      keep the old shell and load old hashed resources that were deleted, causing a white screen -- deciding by
      content-type rather than by route is what covers entries like "/" and "/login" that land on the native
      fallback.
    - Hashed resources under ``/assets/`` (including 304 revalidation responses) are set immutable; failure
      responses such as 404 are not cached.

    Pure ASGI implementation rather than BaseHTTPMiddleware: this is a global middleware acting on every request,
    and BaseHTTPMiddleware's anyio TaskGroup + contextvars copying would add extra overhead to each request.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_hashed_asset = scope["path"].startswith(_HASHED_FRONTEND_ASSETS_PREFIX)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if headers.get("content-type", "").lower().startswith("text/html"):
                    headers["Cache-Control"] = _SPA_SHELL_CACHE_CONTROL
                elif is_hashed_asset and message["status"] in (200, 206, 304):
                    headers["Cache-Control"] = _HASHED_ASSET_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_wrapper)


app.add_middleware(FrontendCacheHeadersMiddleware)


class ResponseCompressionMiddleware:
    """gzip compression for text responses such as JSON / JS / CSS / HTML.

    Reuses Starlette GZip's default exclusion list (text/event-stream and already compressed media types such as
    image/audio/video); 206 partial responses pass through as is; streaming responses use Z_SYNC_FLUSH per chunk
    without batching. Response headers of excluded types are released immediately by Starlette (>= 1.8), so event
    streams receive headers before the first event. compresslevel uses zlib's default level 6: the size gain on
    JSON/JS is nearly the same as 9, at much lower CPU cost.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        responder: ASGIApp
        if "gzip" in Headers(scope=scope).get("accept-encoding", ""):
            responder = GZipResponder(self.app, minimum_size=500, compresslevel=6)
        else:
            responder = IdentityResponder(self.app, minimum_size=500)
        await responder(scope, receive, send)


# Outermost: the frontend cache header middleware rewrites response headers, and compression does not change
#            content-type, so their order does not matter
app.add_middleware(ResponseCompressionMiddleware)


# Frontend build output: SPA static file serving. The fallback only applies to GET/HEAD, so write requests that stray
# onto page paths no longer return the page. The mount condition must check index.html rather than the directory:
# app.frontend validates the fallback file at startup, and an incomplete build output would raise RuntimeError and
# take down the whole app (including all APIs)
frontend_dist_dir = PROJECT_ROOT / "frontend" / "dist"

if (frontend_dist_dir / "index.html").is_file():

    def _spa_deep_link_response(rest: str) -> FileResponse:
        # The last segment of an SPA deep link may carry an extension (such as /app/projects/x/source/chapter1.txt);
        # app.frontend's fallback would treat it as a static resource request and return 404, so explicitly fall back
        # to the SPA shell here. This route is registered before app.frontend, so any request under /app/ reaches here
        # first -- if the build output happens to contain a real static file under dist/app/... (URL path following
        # the same mapping as app.frontend, i.e. the same path relative to the dist root), that file must be returned
        # first so it is not unconditionally shadowed. rest is a user-controlled URL segment: anything escaping the
        # root degrades to the SPA shell, never exposing files outside dist
        candidate = try_safe_join(frontend_dist_dir / "app", rest, require_file=True)
        if candidate is not None:
            return FileResponse(candidate)
        return FileResponse(frontend_dist_dir / "index.html")

    @app.get("/app/{_rest:path}", include_in_schema=False)
    async def spa_deep_link(_rest: str) -> FileResponse:
        # Probing the static file and constructing FileResponse (the first guess_type loads the system mime table)
        # both touch disk, so the whole thing is offloaded to a thread.
        return await asyncio.to_thread(_spa_deep_link_response, _rest)

    app.frontend("/", directory=frontend_dist_dir, fallback="index.html")
else:
    logger.warning("frontend/dist/index.html does not exist, skipping the frontend mount (the API is unaffected)")


def _main_uvicorn_args(platform_name: str = sys.platform) -> tuple[str | FastAPI, dict[str, Any]]:
    """App and arguments that ``__main__`` hands to ``uvicorn.run``.

    reload only accepts an import string. On Windows, once uvicorn enables reload it switches to SelectorEventLoop,
    which does not support subprocesses, so the built-in Agent cannot launch the Claude Code CLI; hence no reload on
    Windows.
    """
    host, port = _resolve_listen_addr()
    options = {"host": host, "port": port, "timeout_graceful_shutdown": 10}
    if platform_name == "win32":
        return app, {**options, "reload": False}
    return "server.app:app", {**options, "reload": True, "reload_dirs": ["server", "lib"]}


if __name__ == "__main__":
    import uvicorn

    _target, _options = _main_uvicorn_args()
    uvicorn.run(_target, **_options)
