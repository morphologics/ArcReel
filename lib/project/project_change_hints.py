"""
Lightweight project change hint bus used by the workspace realtime layer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock
from typing import Any, Literal

from lib.i18n import DEFAULT_LOCALE, _

logger = logging.getLogger(__name__)

ProjectChangeSource = Literal["webui", "worker", "filesystem"]
ProjectChangeListener = Callable[[str, ProjectChangeSource, tuple[str, ...]], None]
ProjectChangeBatch = dict[str, Any]
ProjectChangeBatchListener = Callable[
    [str, ProjectChangeSource, tuple[ProjectChangeBatch, ...]],
    None,
]
ProjectSignalListener = Callable[[str, tuple[ProjectChangeBatch, ...]], None]

_current_source: ContextVar[ProjectChangeSource] = ContextVar(
    "project_change_source",
    default="filesystem",
)
_listeners: list[ProjectChangeListener] = []
_batch_listeners: list[ProjectChangeBatchListener] = []
_signal_listeners: list[ProjectSignalListener] = []
_listeners_lock = RLock()


def build_change_label(label_key: str, **params: Any) -> dict[str, Any]:
    """Build the label triplet carried by one project change.

    ``label_key`` + ``label_params`` are the stable contract; the UI looks them up in the user's language to render
    the text. ``label`` is the same entry rendered in the default language, serving only logs and old consumers that
    don't recognize the key; it is not a source of UI text.

    ``label_key`` + ``label_params`` 是稳定契约，界面按用户语言查表成文；``label`` 是同一
    条目的默认语言渲染结果，只服务日志与不识别 key 的旧消费方，不作为界面文案来源。
    """
    return {
        "label": _(f"event_label_{label_key}", locale=DEFAULT_LOCALE, **params),
        "label_key": label_key,
        "label_params": dict(params),
    }


def get_project_change_source() -> ProjectChangeSource:
    """Return the current source label for project mutations."""
    return _current_source.get()


@contextmanager
def project_change_source(source: ProjectChangeSource):
    """Temporarily tag project mutations with a source label."""
    token = _current_source.set(source)
    try:
        yield
    finally:
        _current_source.reset(token)


def emit_project_change_hint(
    project_name: str,
    source: ProjectChangeSource | None = None,
    changed_paths: Iterable[str] | None = None,
) -> None:
    """Notify listeners that project files were just written."""
    resolved_source = source or get_project_change_source()
    paths = tuple(dict.fromkeys(str(path) for path in (changed_paths or ())))
    with _listeners_lock:
        listeners = list(_listeners)

    for listener in listeners:
        try:
            listener(project_name, resolved_source, paths)
        except Exception:
            logger.exception("project change hint listener failed")


def register_project_change_listener(
    listener: ProjectChangeListener,
) -> Callable[[], None]:
    """Register a listener. Returns an unregister callback."""
    with _listeners_lock:
        _listeners.append(listener)

    def unregister() -> None:
        with _listeners_lock:
            try:
                _listeners.remove(listener)
            except ValueError:
                return

    return unregister


def emit_project_change_batch(
    project_name: str,
    changes: Iterable[ProjectChangeBatch],
    source: ProjectChangeSource | None = None,
) -> None:
    """Notify listeners with a ready-to-broadcast project change batch."""
    resolved_source = source or get_project_change_source()
    payload = tuple(dict(change) for change in changes)
    if not payload:
        return

    with _listeners_lock:
        listeners = list(_batch_listeners)

    for listener in listeners:
        try:
            listener(project_name, resolved_source, payload)
        except Exception:
            logger.exception("project change batch listener failed")


def register_project_change_batch_listener(
    listener: ProjectChangeBatchListener,
) -> Callable[[], None]:
    """Register a batch listener. Returns an unregister callback."""
    with _listeners_lock:
        _batch_listeners.append(listener)

    def unregister() -> None:
        with _listeners_lock:
            try:
                _batch_listeners.remove(listener)
            except ValueError:
                return

    return unregister


def emit_project_signal_batch(project_name: str, changes: Iterable[ProjectChangeBatch]) -> None:
    """Notify signal listeners with changes that describe no project file change (task queued / started).

    Unlike :func:`emit_project_change_batch`, a signal makes the event stream re-read nothing: it is broadcast as is
    (after a short coalescing window) with the fingerprint the subscribers already have.

    向信号监听者通告不对应任何项目文件变化的变更（任务入队 / 开始执行）。

    与 :func:`emit_project_change_batch` 不同，信号不让事件流重读项目：它（经一个短的合并窗口后）
    原样广播，指纹沿用订阅者已有的那个。
    """
    payload = tuple(dict(change) for change in changes)
    if not payload:
        return

    with _listeners_lock:
        listeners = list(_signal_listeners)

    for listener in listeners:
        try:
            listener(project_name, payload)
        except Exception:
            logger.exception("project signal listener failed")


def register_project_signal_listener(listener: ProjectSignalListener) -> Callable[[], None]:
    """Register a signal listener. Returns an unregister callback."""
    with _listeners_lock:
        _signal_listeners.append(listener)

    def unregister() -> None:
        with _listeners_lock:
            try:
                _signal_listeners.remove(listener)
            except ValueError:
                return

    return unregister
