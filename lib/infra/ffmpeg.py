"""The single locator of the bundled ffmpeg.

Always uses the ffmpeg shipped in the ``imageio-ffmpeg`` wheel: ignores the system PATH, does not read
``IMAGEIO_FFMPEG_EXE``, offers no path config; every environment uses the same build. All ffmpeg call sites in the
repo get it via :func:`ffmpeg_executable`; it has no ffprobe, for media probing see :mod:`lib.infra.media_probe`.

随包 ffmpeg 的唯一查找器。

固定使用 ``imageio-ffmpeg`` wheel 自带的 ffmpeg：不看系统 PATH、不读 ``IMAGEIO_FFMPEG_EXE``、
不提供路径配置，所有环境用同一个构建。仓库内调用 ffmpeg 的地方都经 :func:`ffmpeg_executable`
取用它；它不带 ffprobe，媒体探测见 :mod:`lib.infra.media_probe`。
"""

from __future__ import annotations

import functools
import importlib.resources
import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from imageio_ffmpeg import binaries

logger = logging.getLogger(__name__)

_SELF_CHECK_TIMEOUT_SECONDS = 30.0

VersionRunner = Callable[[Path], "subprocess.CompletedProcess[bytes]"]


class FfmpegUnavailableError(RuntimeError):
    """The bundled ffmpeg is unavailable in the current environment; the message is the reason. / 随包 ffmpeg 在当前环境不可用；消息即不可用原因。"""


@dataclass(frozen=True, slots=True)
class FfmpegStatus:
    """Self-check verdict of the bundled ffmpeg. ``unavailable_reason`` None means available.

    随包 ffmpeg 的自检结论。``unavailable_reason`` 为 None 即可用。"""

    executable: Path | None
    version: str | None
    unavailable_reason: str | None

    @property
    def available(self) -> bool:
        return self.unavailable_reason is None


def _run_version(executable: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(executable), "-version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=_SELF_CHECK_TIMEOUT_SECONDS,
        check=False,
    )


def inspect_bundled_ffmpeg(binaries_dir: Path, *, run_version: VersionRunner = _run_version) -> FfmpegStatus:
    """Locate the bundled ffmpeg in ``binaries_dir`` and run a ``-version`` self-check.

    The imageio-ffmpeg platform wheel puts only one ``ffmpeg-*`` executable for the current platform in that dir; sdist
    installs or unsupported platforms don't have it.

    在 ``binaries_dir`` 中定位随包 ffmpeg 并运行 ``-version`` 自检。

    imageio-ffmpeg 的平台 wheel 在该目录只放当前平台的一个 ``ffmpeg-*`` 可执行文件；
    sdist 安装或不受支持的平台没有这个文件。
    """
    candidates = sorted(entry for entry in binaries_dir.iterdir() if entry.name.startswith("ffmpeg-"))
    if len(candidates) != 1:
        return FfmpegStatus(None, None, "imageio-ffmpeg does not ship an ffmpeg executable for this platform")
    executable = candidates[0]
    try:
        result = run_version(executable)
    except (OSError, subprocess.SubprocessError) as exc:
        return FfmpegStatus(executable, None, f"Bundled ffmpeg cannot run: {exc}")
    if result.returncode != 0:
        return FfmpegStatus(executable, None, f"Bundled ffmpeg self-check failed: exit code {result.returncode}")
    lines = result.stdout.decode(errors="replace").splitlines()
    return FfmpegStatus(executable, lines[0].strip() if lines else None, None)


@functools.cache
def ffmpeg_status() -> FfmpegStatus:
    """Self-check verdict of the bundled ffmpeg; checked once on first call, the verdict is fixed for the process.

    Called once at service startup, later calls only read the cache; final cut rendering reports the unavailable reason
    from it.

    随包 ffmpeg 的自检结论；首次调用时自检一次，结论在进程内固定。

    服务启动时先调用一次，之后的调用只读缓存；成片渲染据此报明不可用原因。
    """
    return inspect_bundled_ffmpeg(Path(str(importlib.resources.files(binaries))))


def ffmpeg_executable() -> str:
    """Executable path of the bundled ffmpeg.

    Raises:
        FfmpegUnavailableError: the self-check failed; the message is the reason.

    随包 ffmpeg 的可执行文件路径。

    Raises:
        FfmpegUnavailableError: 自检未通过，消息为不可用原因。
    """
    status = ffmpeg_status()
    if status.executable is None or status.unavailable_reason is not None:
        raise FfmpegUnavailableError(status.unavailable_reason or "Bundled ffmpeg is unavailable")
    return str(status.executable)


def local_file_input(path: Path) -> list[str]:
    """ffmpeg args that take ``path`` as a local file input.

    The input is opened via the ``file:`` protocol with ``-protocol_whitelist file``: media files may embed playlist
    references such as HLS/RTMP, and with this restriction ffmpeg won't follow those protocols into network requests.

    把 ``path`` 作为本地文件输入的 ffmpeg 参数。

    输入经 ``file:`` 协议打开并限定 ``-protocol_whitelist file``：媒体文件可能嵌套
    HLS/RTMP 等播放列表引用，限定后 ffmpeg 不跟随其中的协议发起网络请求。
    """
    return ["-protocol_whitelist", "file", "-i", f"file:{path}"]


def log_ffmpeg_status() -> FfmpegStatus:
    """Run the self-check and log the verdict, for calling at service startup. / 执行自检并记录结论，供服务启动时调用。"""
    status = ffmpeg_status()
    if status.available:
        logger.info("bundled ffmpeg available: %s (%s)", status.version, status.executable)
    else:
        logger.warning("bundled ffmpeg unavailable: %s", status.unavailable_reason)
    return status


def reset_for_tests() -> None:
    """test helper -- clear the process-level self-check cache. / test helper —— 清除进程级自检缓存。"""
    ffmpeg_status.cache_clear()
