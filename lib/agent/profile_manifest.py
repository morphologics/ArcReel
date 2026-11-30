"""Profile manifest materialization system.

把 agent_runtime_profile/.claude/ 和 CLAUDE.md 物化到各项目 {project}/.claude/ +
CLAUDE.md。manifest + sha256 区分三种状态：未改的内置 skill / 用户修改 / 用户主动删除。

manifest 落在 ``{project_dir}/.arcreel_profile_manifest.json``（项目根，跨 .claude
和顶层 CLAUDE.md 一并管理）。schema 版本化，``profile_id`` 不匹配等价于 reset。

决策表共 15 行覆盖 ``{P 存/缺} × {D 存/缺} × {M 无/active/tombstone}``，由
``_apply_decision`` 用 match 实现 exhaustive，任何未列状态显式 NotImplementedError。
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal, cast

import portalocker

from lib.artifacts.formal_write import project_metadata_lock
from lib.infra.content_digest import sha256_file
from lib.infra.path_safety import PathTraversalError, safe_join
from lib.project import project_trash

logger = logging.getLogger(__name__)

MANIFEST_FILENAME = ".arcreel_profile_manifest.json"
LOCK_FILENAME = ".profile_sync.lock"
MANIFEST_SCHEMA_VERSION = 1
EXPECTED_PROFILE_ID = "arcreel/builtin"
LOCK_TIMEOUT_SECONDS = 10

# The two roots to materialize on the profile side: the ``.claude/**`` tree + top-level ``CLAUDE.md``
_PROFILE_TREE_ROOT = ".claude"
_PROFILE_TOP_FILE = "CLAUDE.md"


class ProfileMissingError(RuntimeError):
    """Profile directory does not exist → deployment error. Materialization refuses to run to avoid mass-pruning all projects."""


class ProfileEmptyError(RuntimeError):
    """Profile directory has no materializable files → deployment error. Likewise refuses to run."""


class ProfileMisconfiguredError(RuntimeError):
    """Invalid variant files on the profile side (pair missing or coexisting with the generic file) → deployment error. Materialization refuses to run."""


ContentMode = Literal["narration", "drama", "ad"]
VALID_CONTENT_MODES: frozenset[str] = frozenset({"narration", "drama", "ad"})


def _is_skippable_dest(rel: str) -> bool:
    return rel in (MANIFEST_FILENAME, LOCK_FILENAME)


def _walk_files(root: Path, rel_to: Path) -> set[str]:
    out: set[str] = set()
    if not root.is_dir():
        return out
    for p in root.rglob("*"):
        if p.is_file():
            out.add(p.relative_to(rel_to).as_posix())
    return out


def _parse_variant_suffix(rel: str) -> tuple[str, str | None]:
    """Split ``foo.narration.md`` into (logical_rel="foo.md", mode="narration").
    Non-variant files return (rel, None). Only the last segment of the stem is recognized.
    """
    path = PurePosixPath(rel)
    # path.stem is the part without the last extension; split once more to get the "second-outermost suffix"
    stem_parts = path.stem.rsplit(".", 1)
    if len(stem_parts) == 2 and stem_parts[1] in VALID_CONTENT_MODES:
        # Reassemble as logical_parent/<logical_stem><ext>; for top-level files parent == PurePosixPath('.'),
        # ``PurePosixPath('.') / 'foo.md'`` still yields ``PurePosixPath('foo.md')``, so no separate branch is needed
        logical_name = stem_parts[0] + path.suffix
        return (path.parent / logical_name).as_posix(), stem_parts[1]
    return rel, None


def enumerate_profile_files(profile_dir: Path) -> set[str]:
    """Set of POSIX relative paths of all source files in the profile (including CLAUDE.<mode>.md variants).

    At the top level only the CLAUDE family is collected: ``CLAUDE.md`` + ``CLAUDE.<mode>.md``. Other top-level files are
    deliberately ignored to stay symmetric with ``enumerate_dest_files`` -- otherwise the source side would see them and
    the destination side wouldn't, and the state machine would put those "destination missing" files into the tombstone
    branch. If new top-level logical files are ever needed, update both this and ``enumerate_dest_files``.
    """
    files: set[str] = set()
    if profile_dir.is_dir():
        for p in profile_dir.iterdir():
            if not p.is_file():
                continue
            logical, _ = _parse_variant_suffix(p.name)
            if logical == _PROFILE_TOP_FILE:
                files.add(p.name)
    files |= _walk_files(profile_dir / _PROFILE_TREE_ROOT, profile_dir)
    return files


def resolve_profile_files_for_mode(
    profile_dir: Path,
    content_mode: ContentMode,
) -> dict[str, str]:
    """Project the profile-side file tree into a ``{logical_rel: source_rel}`` mapping.

    Generic files: logical_rel == source_rel.
    Variant files: only the one matching ``content_mode`` is kept; logical_rel drops the ``.<mode>`` suffix.

    Raises:
        ValueError: content_mode not in ``VALID_CONTENT_MODES``
        ProfileMisconfiguredError: any variant pair missing / generic + variant coexisting



    Raises:
    """
    if content_mode not in VALID_CONTENT_MODES:
        raise ValueError(f"content_mode must be one of {VALID_CONTENT_MODES}, got {content_mode!r}")

    profile_files = enumerate_profile_files(profile_dir)

    # variants[logical_rel][mode] = source_rel
    variants: dict[str, dict[str, str]] = {}
    commons: dict[str, str] = {}
    for src in profile_files:
        logical, mode = _parse_variant_suffix(src)
        if mode is None:
            commons[logical] = src
        else:
            variants.setdefault(logical, {})[mode] = src

    collisions = set(commons) & set(variants)
    if collisions:
        sample = sorted(collisions)[0]
        raise ProfileMisconfiguredError(
            f"profile has both common and variant for {sample!r}; remove one. all collisions: {sorted(collisions)}"
        )

    for logical, by_mode in variants.items():
        missing = VALID_CONTENT_MODES - set(by_mode)
        if missing:
            raise ProfileMisconfiguredError(
                f"profile variant {logical!r} missing variant for mode(s): {sorted(missing)}; "
                f"all variants of a logical file must exist together"
            )

    mapping: dict[str, str] = dict(commons)
    for logical, by_mode in variants.items():
        mapping[logical] = by_mode[content_mode]
    return mapping


@contextlib.contextmanager
def _project_lock(project_dir: Path):
    """``portalocker.Lock`` follows symlinks with its internal ``open()`` on the path. If an attacker plants a
    ``.profile_sync.lock`` symlink → ``/etc/x``, the locking step would already truncate a file outside the project.
    So we open the fd ourselves with ``os.open(O_CREAT|O_WRONLY|O_NOFOLLOW)``, making a symlink lock file fail with
    ELOOP; with the real fd we lock via portalocker's lower-level ``lock()`` / ``unlink()``, polling for the timeout ourselves.

    On Windows ``os`` has no ``O_NOFOLLOW`` (POSIX only), so it degrades to an lstat pre-check + ``os.open`` without the
    flag. Creating symlinks on Windows requires SeCreateSymbolicLinkPrivilege or developer mode, so the attack model is
    weak anyway; the TOCTOU window between pre-check and open is consistent with ArcReel's deployment model of a local user
    with portalocker holding the lock.
    """
    lock_path = project_dir / LOCK_FILENAME
    if lock_path.is_symlink():
        raise ValueError(f"lock path is a symlink, refusing: {lock_path}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY | o_nofollow, 0o600)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise ValueError(f"lock path is a symlink, refusing: {lock_path}") from e
        raise
    f = os.fdopen(fd, "wb")
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    try:
        while True:
            try:
                portalocker.lock(f, portalocker.LOCK_EX | portalocker.LOCK_NB)
                break
            except (portalocker.AlreadyLocked, portalocker.LockException):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        try:
            yield
        finally:
            portalocker.unlock(f)
    finally:
        f.close()


def _ensure_dest_within(project_dir: Path, rel: str) -> Path:
    """``project_dir / rel`` must still be inside ``project_dir`` after resolution, otherwise ``raise``.

    Prevents a malicious symlink from leading materialization I/O outside the project root. Attack model: an imported
    archive / a symlink placed by the user makes ``.claude`` or one of its ancestors point to an external location such
    as ``/etc``, and running ``_safe_copy`` / ``_safe_unlink_if_file`` during sync would read/write files outside the project.

    rel itself has already gone through ``_normalize_profile_rel_path`` (force_resync) or comes from enumerating real
    file system paths (main entry), so its shape is trusted; this layer only guards against a dest-side symlink springboard.
    """
    # Segments of the rel path may not exist yet → realpath stops at the first missing segment, still correctly reflecting the prefix.
    try:
        return safe_join(project_dir, rel, allow_base=True)
    except PathTraversalError as exc:
        raise ValueError(f"dest path escapes project_dir: {rel!r}") from exc


def _normalize_profile_rel_path(rel: object) -> str:
    """force_resync's ``paths`` come from the UI / external input; absolute paths and ``..`` must be rejected,
    otherwise ``profile_dir / rel`` and ``project_dir / rel`` would escape the profile / project root and read/write
    any writable file.

    Validation rules: POSIX relative path, no ``..``, not the manifest itself or the lock file.
    Returns the normalized POSIX string.
    """
    if not isinstance(rel, str) or rel == "":
        raise ValueError(f"Invalid profile sync path: {rel!r}")
    pp = PurePosixPath(rel)
    # PurePosixPath already collapses repeated slashes and strips ``.`` segments, so ``parts`` can't contain empty strings;
    # ``..`` segments are kept and must be rejected explicitly to block path traversal.
    if pp.is_absolute() or ".." in pp.parts:
        raise ValueError(f"Invalid profile sync path: {rel!r}")
    out = pp.as_posix()
    if _is_skippable_dest(out):
        raise ValueError(f"Path not eligible for profile sync: {rel!r}")
    return out


def enumerate_dest_files(project_dir: Path) -> set[str]:
    """Set of ``.claude/**`` + ``CLAUDE.md`` within the project, skipping the manifest and lock file themselves."""
    files: set[str] = set()
    if (project_dir / _PROFILE_TOP_FILE).is_file():
        files.add(_PROFILE_TOP_FILE)
    dest_tree = project_dir / _PROFILE_TREE_ROOT
    if dest_tree.is_symlink():
        raise ValueError(f"profile tree is a symlink, refusing to enumerate: {dest_tree}")
    files |= {rel for rel in _walk_files(dest_tree, project_dir) if not _is_skippable_dest(rel)}
    return files


def _enumerate_dest_symlinks(project_dir: Path) -> set[str]:
    """Return profile symlink entries without traversing directory targets."""
    links: set[str] = set()
    dest_top = project_dir / _PROFILE_TOP_FILE
    if dest_top.is_symlink():
        links.add(_PROFILE_TOP_FILE)

    dest_tree = project_dir / _PROFILE_TREE_ROOT
    if not dest_tree.is_dir() or dest_tree.is_symlink():
        return links
    for dirpath, dirnames, filenames in os.walk(dest_tree, followlinks=False):
        for name in (*dirnames, *filenames):
            path = Path(dirpath) / name
            if path.is_symlink():
                links.add(path.relative_to(project_dir).as_posix())
    return links


@dataclasses.dataclass
class Manifest:
    schema_version: int
    profile_id: str
    entries: dict[str, dict]
    # None ≡ "not migrated": from old manifests written before the content_mode field was introduced; the first new sync
    # backfills the actual mode via the needs_migration path without triggering a destructive reset.
    # Non-empty ≡ the content_mode used in the last sync; a mismatch with the current request triggers a reset.
    content_mode: ContentMode | None = None

    @classmethod
    def empty(cls) -> Manifest:
        return cls(
            schema_version=MANIFEST_SCHEMA_VERSION,
            profile_id=EXPECTED_PROFILE_ID,
            entries={},
            content_mode=None,
        )

    def to_jsonable(self) -> dict:
        data: dict = {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "entries": dict(sorted(self.entries.items())),
        }
        # Omit the field when None: compatible with the compact shape of old manifests + less diff noise
        if self.content_mode is not None:
            data["content_mode"] = self.content_mode
        return data

    def normalized_bytes(self) -> bytes:
        """Deterministic serialization: sort_keys + indent + UTF-8, for diff-friendliness + pre-write comparison."""
        return json.dumps(
            self.to_jsonable(),
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
        ).encode("utf-8")


def load_manifest(project_dir: Path) -> tuple[Manifest, bytes] | None:
    """Read the manifest and return ``(manifest, raw_bytes)``.

    Returns None in any of these cases (triggers the first-migration branch):
    - file does not exist
    - JSON is corrupt
    - schema_version mismatch (a destructive wipe is cleaner than logic for old versions)
    - profile_id mismatch (switching profile = switching source = equivalent to reset)
    """
    path = project_dir / MANIFEST_FILENAME
    # A manifest in symlink form is not trusted: ``read_bytes`` would follow the symlink and read an external file
    # (information leak + sync deciding based on a wrong manifest). Treat it as corrupt → reset.
    if path.is_symlink():
        logger.warning("manifest %s is a symlink, refusing to follow; will reset", path)
        return None
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    # Deliberately don't swallow PermissionError / OSError -- those are real I/O faults; a silent reset would escalate
    # a transient problem into destructively overwriting the project's .claude/CLAUDE.md.
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("manifest %s corrupt, will reset", path)
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        logger.info("manifest %s schema_version mismatch, will reset", path)
        return None
    if data.get("profile_id") != EXPECTED_PROFILE_ID:
        logger.info("manifest %s profile_id mismatch, will reset", path)
        return None
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return None
    # Every entry must be a dict, and both active/tombstone shapes must be well-formed.
    # If not, treat the manifest as corrupt and reset, rather than letting the downstream _apply_decision
    # hit AttributeError and crash entirely.
    for key, entry in entries.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            logger.warning("manifest %s has malformed entry %r, will reset", path, key)
            return None
        source = entry.get("source")
        if source == "profile":
            if not isinstance(entry.get("sha256"), str):
                logger.warning("manifest %s entry %s missing sha256, will reset", path, key)
                return None
        elif source == "tombstone":
            pass
        else:
            logger.warning("manifest %s entry %s unknown source=%r, will reset", path, key, source)
            return None
    raw_mode = data.get("content_mode")
    content_mode: ContentMode | None
    if raw_mode is None:
        content_mode = None
    elif isinstance(raw_mode, str) and raw_mode in VALID_CONTENT_MODES:
        content_mode = cast(ContentMode, raw_mode)
    else:
        logger.warning("manifest %s invalid content_mode=%r, will reset", path, raw_mode)
        return None
    return (
        Manifest(
            schema_version=data["schema_version"],
            profile_id=data["profile_id"],
            entries=entries,
            content_mode=content_mode,
        ),
        raw,
    )


def save_manifest(
    project_dir: Path,
    manifest: Manifest,
    original_bytes: bytes | None = None,
) -> bool:
    """Atomic write + in-memory pre-write comparison. Returns whether it actually wrote to disk.

    When ``original_bytes is None`` (first migration) it writes directly; otherwise it skips the write if the
    normalized bytes equal the original.
    """
    new_bytes = manifest.normalized_bytes()
    if original_bytes is not None and new_bytes == original_bytes:
        return False
    path = project_dir / MANIFEST_FILENAME
    # Use mkstemp instead of ``path.with_suffix("...tmp")``: a predictable name could be pre-planted by an attacker as a
    # symlink → /etc/x, and the write would follow it and truncate a file outside the project. mkstemp uses
    # O_CREAT|O_EXCL|O_RDWR + an unpredictable name + same dir, rejecting symlinks cross-platform.
    # os.replace uses rename(2); even if dst is a symlink it only replaces the symlink itself, not its target.
    parent = path.parent
    fd, tmp_str = tempfile.mkstemp(prefix=MANIFEST_FILENAME + ".", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(new_bytes)
        os.replace(tmp_str, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_str)  # hard-delete: temp -- 清单原子写的临时文件
        raise
    return True


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _profile_active_entry(sha: str, size: int) -> dict:
    return {"sha256": sha, "size": size, "source": "profile"}


def _tombstone_entry() -> dict:
    return {"source": "tombstone", "deleted_at": _now_iso()}


def _safe_unlink_if_file(path: Path) -> None:
    # ``is_file`` follows symlinks (stat), ``unlink`` does not (lstat). Combined semantics:
    # symlink to file → recognized as True, unlink removes the symlink itself, not the target;
    # real file → recognized True + unlink. This is safe; the target file is never deleted by mistake.
    if path.is_file():
        # profile-materialized file removed upstream and not modified by the user; can be re-materialized from the profile
        path.unlink()  # hard-delete: derived -- 上游移除且用户未改过的 profile 物化文件，可由 profile 重新物化


def _safe_copy(source: Path, dest: Path) -> None:
    """Copy src → dest, first removing a dest in symlink form.

    TOCTOU defense: between the ``_ensure_dest_within`` guard and here, dest may be raced by an external process into a
    symlink pointing outside the project. A plain ``shutil.copy2`` would follow the symlink and write a file outside the
    project -- even if the argument is a resolved absolute path, ``open()`` still resolves the string at write time. So
    when dest is a symlink we ``unlink`` it first (lstat doesn't dereference; it removes the symlink itself) and then
    write, narrowing the file-level race window to microseconds between unlink→open.

    Residual risk: if a parent directory of dest (``.claude`` or higher) is raced into a symlink pointing outside the
    project, it is still followed. ArcReel project directories are created by the server itself, ordinary users have no
    shell + portalocker holds the lock, so this attack requires an external root process; we accept the residual risk.
    Full defense would need openat + O_NOFOLLOW validation at every path level, an engineering cost beyond the attack model.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        # remove a symlink at the destination before copying, to avoid writing through to the link target
        dest.unlink()  # hard-delete: infra -- 复制前移除目标处的符号链接，防止写穿到链接目标
    # Reject the case where dest is a real directory: ``shutil.copy2(src, dest_dir)`` would copy to an unexpected path
    # ``dest_dir/src.name`` instead of failing. In the decision table rel is always file-level, so dest being a directory
    # = a same-named directory planted by the user/archive; fail explicitly so the caller counts errors.
    if dest.exists() and dest.is_dir():
        raise ValueError(f"dest is a directory, refusing copy: {dest}")
    shutil.copy2(source, dest)


def _new_stats() -> dict:
    return {
        "created": 0,
        "repaired": 0,
        "skipped": 0,
        "errors": 0,
        "upgraded": 0,
        "user_modified": 0,
        "user_only": 0,
        "pruned": 0,
        "orphaned": 0,
        "deleted_user": 0,
        "tombstoned": 0,
        "unchanged": 0,
        "collision": 0,
        "migrated_total": 0,
    }


def _trash_discarded_files(profile_dir: Path, project_dir: Path, mapping: dict[str, str]) -> None:
    """Files a reset would lose (project-only ones, and ones whose content differs from the built-in profile) first become a deletion record.

    Only regular files are collected; symlinked directories are not entered, and the link itself is not content.
    """
    discarded: list[str] = []
    top = project_dir / _PROFILE_TOP_FILE
    candidates = [top] if top.is_file() and not top.is_symlink() else []
    tree = project_dir / _PROFILE_TREE_ROOT
    if tree.is_dir() and not tree.is_symlink():
        for dirpath, _dirnames, filenames in os.walk(tree, followlinks=False):
            candidates.extend(Path(dirpath) / name for name in filenames)
    for path in candidates:
        rel = path.relative_to(project_dir).as_posix()
        if path.is_symlink() or not path.is_file() or _is_skippable_dest(rel):
            continue
        source = profile_dir / mapping[rel] if rel in mapping else None
        if source is None or not source.is_file() or sha256_file(source) != sha256_file(path):
            discarded.append(rel)
    if not discarded:
        return
    with project_metadata_lock(project_dir):
        project_trash.record_deletion(
            project_dir, {"kind": "agent_profile", "path": _PROFILE_TREE_ROOT}, sorted(discarded)
        )


def _full_reset_from_profile(
    profile_dir: Path,
    project_dir: Path,
    mapping: dict[str, str],
    *,
    content_mode: ContentMode | None = None,
) -> dict:
    """Delete dest, fully materialize from the profile, write the manifest baseline.

    Scenarios: manifest missing / corrupt / schema_version mismatch / profile_id mismatch /
    content_mode mismatch (destructive mode switch).

    Args:
        mapping: ``{logical_rel: source_rel}`` mapping, produced by resolve_profile_files_for_mode.
        content_mode: content_mode field written to the manifest; omitted when None (old force_resync path).



    Args:
    """
    stats = _new_stats()

    # Clear both dest-side roots -- this must cover every file system type, otherwise the subsequent mkdir()/_safe_copy()
    # would be blocked by a placeholder of the "wrong type" (a regular file ``.claude`` / a directory ``CLAUDE.md``), leaving
    # the reset half-done + an incomplete manifest.
    dest_tree = project_dir / _PROFILE_TREE_ROOT
    dest_top = project_dir / _PROFILE_TOP_FILE
    _trash_discarded_files(profile_dir, project_dir, mapping)
    # What is deleted below is only files identical to the built-in profile that are immediately re-materialized, plus symlinks and directories: customizations already went to the trash.
    if dest_tree.is_symlink() or dest_tree.is_file():
        # customizations already in the trash, the rest re-materialized from the profile
        dest_tree.unlink()  # hard-delete: derived -- 定制已进回收站，其余由 profile 重新物化
    elif dest_tree.is_dir():
        # customizations already in the trash, the rest re-materialized from the profile
        shutil.rmtree(dest_tree)  # hard-delete: derived -- 定制已进回收站，其余由 profile 重新物化
    if dest_top.is_symlink() or dest_top.is_file():
        # customizations already in the trash, the rest re-materialized from the profile
        dest_top.unlink()  # hard-delete: derived -- 定制已进回收站，其余由 profile 重新物化
    elif dest_top.is_dir():
        # customizations already in the trash, the rest re-materialized from the profile
        shutil.rmtree(dest_top)  # hard-delete: derived -- 定制已进回收站，其余由 profile 重新物化

    manifest = Manifest.empty()
    for rel in sorted(mapping):
        source_rel = mapping[rel]
        source = profile_dir / source_rel
        try:
            _safe_copy(source, project_dir / rel)
            sha = sha256_file(source)
            size = source.stat().st_size
            manifest.entries[rel] = _profile_active_entry(sha, size)
            stats["migrated_total"] += 1
            stats["created"] += 1
        except OSError as e:
            logger.warning("profile reset skip %s: %s", rel, e)
            stats["errors"] += 1

    manifest.content_mode = content_mode
    save_manifest(project_dir, manifest, original_bytes=None)
    return stats


def _apply_decision(
    profile_dir: Path,
    project_dir: Path,
    rel: str,
    source_rel: str,
    p_exists: bool,
    d_exists: bool,
    m: dict | None,
    manifest: Manifest,
    stats: dict,
) -> None:
    """Apply the decision table to a single file. OSError is caught by the caller.

    Args:
        rel: dest-side logical relative path (without .<mode> suffix), used for manifest.entries and the dest path.
        source_rel: actual profile-side relative file path (may carry a .<mode> suffix), used to read the profile file.


    Args:
    """
    if m is None:
        m_kind = "none"
    elif m.get("source") == "tombstone":
        m_kind = "tombstone"
    else:
        m_kind = "active"

    p = profile_dir / source_rel
    d = project_dir / rel
    # p_hash/p_size are only read in match branches where p_exists=True, so when it doesn't exist an empty string/0 placeholder
    # is enough (never on the write path), and the type system sees non-Optional, saving 4 narrowing asserts.
    p_hash = sha256_file(p) if p_exists else ""
    p_size = p.stat().st_size if p_exists else 0
    d_hash: str | None = sha256_file(d) if d_exists else None
    m_hash: str | None = m.get("sha256") if (m_kind == "active" and m is not None) else None

    match (p_exists, d_exists, m_kind):
        case (True, False, "none"):
            _safe_copy(p, d)
            manifest.entries[rel] = _profile_active_entry(p_hash, p_size)
            stats["created"] += 1
        case (True, False, "active"):
            manifest.entries[rel] = _tombstone_entry()
            stats["deleted_user"] += 1
            stats["skipped"] += 1
        case (True, True, "active"):
            if d_hash == p_hash and m_hash == p_hash:
                stats["unchanged"] += 1
                stats["skipped"] += 1
            elif d_hash == m_hash and d_hash != p_hash:
                _safe_copy(p, d)
                manifest.entries[rel] = _profile_active_entry(p_hash, p_size)
                stats["upgraded"] += 1
                stats["repaired"] += 1
            elif d_hash != m_hash and d_hash == p_hash:
                manifest.entries[rel] = _profile_active_entry(p_hash, p_size)
                stats["unchanged"] += 1
                stats["skipped"] += 1
            else:
                stats["user_modified"] += 1
                stats["skipped"] += 1
        case (False, True, "active"):
            if d_hash == m_hash:
                # 7 deleted upstream in profile, user didn't modify → delete D at materialization + tombstone
                _safe_unlink_if_file(d)
                manifest.entries[rel] = _tombstone_entry()
                stats["pruned"] += 1
                stats["repaired"] += 1
            else:
                # 8 deleted upstream in profile, user modified → keep D and the old baseline. Keep the entry
                # so the settings page can still recognize this as a legacy customization forked from the built-in profile rather than
                # a project-only file of no origin; later materializations keep protecting it with three-way semantics.
                stats["orphaned"] += 1
                stats["skipped"] += 1
        case (False, True, "none"):
            stats["user_only"] += 1
            stats["skipped"] += 1
        case (True, True, "tombstone"):
            # 10 user deleted then manually restored → clear tombstone, next round treated as user_only
            manifest.entries.pop(rel, None)
            stats["user_only"] += 1
            stats["skipped"] += 1
        case (True, False, "tombstone"):
            stats["tombstoned"] += 1
            stats["skipped"] += 1
        case (False, True, "tombstone"):
            manifest.entries.pop(rel, None)
            stats["user_only"] += 1
            stats["skipped"] += 1
        case (False, False, "tombstone"):
            stats["tombstoned"] += 1
            stats["skipped"] += 1
        case (False, False, "active"):
            # 14 both deleted in the same round → becomes tombstone (implicit assumption: D missing = user deleted it;
            # when a volume switch / fault leaves D temporarily empty, force_resync_profile is needed to clear the tombstone)
            manifest.entries[rel] = _tombstone_entry()
            stats["pruned"] += 1
            stats["repaired"] += 1
        case (True, True, "none"):
            # 15 name collision: profile adds a file + the project happens to already have one with the same name
            if d_hash == p_hash:
                manifest.entries[rel] = _profile_active_entry(p_hash, p_size)
            # Different content → keep D, don't write an entry (next round falls under #9 user_only)
            stats["collision"] += 1
            stats["skipped"] += 1
        case _:
            raise NotImplementedError(f"unreachable case: {p_exists=} {d_exists=} {m_kind=}")


def sync_profile_to_project(
    profile_dir: Path,
    project_dir: Path,
    content_mode: ContentMode,
) -> dict:
    """Main entry for materializing profile → project_dir.

    Raises:
        ProfileMissingError: profile directory does not exist
        ProfileEmptyError: profile directory has no materializable files
        ProfileMisconfiguredError: variant file configuration violation
        ValueError: content_mode is not narration/drama


    Raises:
    """
    if not profile_dir.exists():
        raise ProfileMissingError(f"Profile dir not found: {profile_dir}")
    mapping = resolve_profile_files_for_mode(profile_dir, content_mode)
    if not mapping:
        raise ProfileEmptyError(f"Profile dir empty, likely deploy misconfig: {profile_dir}")

    project_dir.mkdir(parents=True, exist_ok=True)

    with _project_lock(project_dir):
        loaded = load_manifest(project_dir)
        if loaded is None:
            return _full_reset_from_profile(profile_dir, project_dir, mapping, content_mode=content_mode)
        manifest, original_bytes = loaded

        # mode_status: missing(None)=needs_migration, present but mismatched=mismatch → reset
        if manifest.content_mode is not None and manifest.content_mode != content_mode:
            logger.info(
                "manifest %s content_mode %r != requested %r, resetting",
                project_dir / MANIFEST_FILENAME,
                manifest.content_mode,
                content_mode,
            )
            return _full_reset_from_profile(profile_dir, project_dir, mapping, content_mode=content_mode)

        stats = _new_stats()
        dest_files = enumerate_dest_files(project_dir)
        all_keys = mapping.keys() | dest_files | manifest.entries.keys()

        for rel in sorted(all_keys):
            p_exists = rel in mapping
            d_exists = rel in dest_files
            m = manifest.entries.get(rel)
            try:
                _ensure_dest_within(project_dir, rel)
                _apply_decision(
                    profile_dir,
                    project_dir,
                    rel,
                    # source_rel; when rel is not in mapping (p doesn't exist), use rel as a placeholder
                    mapping.get(rel, rel),
                    p_exists,
                    d_exists,
                    m,
                    manifest,
                    stats,
                )
            except ValueError as e:
                logger.warning("profile sync skip %s (escape guard): %s", rel, e)
                stats["errors"] += 1
            except OSError as e:
                logger.warning("profile sync skip %s: %s", rel, e)
                stats["errors"] += 1

        manifest.content_mode = content_mode
        save_manifest(project_dir, manifest, original_bytes)
        return stats


def get_profile_status(
    profile_dir: Path,
    project_dir: Path,
    content_mode: ContentMode,
) -> dict[str, object]:
    """Return project-local files that a full built-in reset would discard.

    A customization is a tracked file whose content differs from its recorded
    built-in baseline, a user deletion of a currently shipped file, or a
    project-only profile file. Unmodified files removed upstream are not
    customizations and are pruned by normal sync.
    """
    if not profile_dir.exists():
        raise ProfileMissingError(f"Profile dir not found: {profile_dir}")
    mapping = resolve_profile_files_for_mode(profile_dir, content_mode)
    if not mapping:
        raise ProfileEmptyError(f"Profile dir empty, likely deploy misconfig: {profile_dir}")

    loaded = load_manifest(project_dir)
    dest_files = enumerate_dest_files(project_dir)
    dest_symlinks = _enumerate_dest_symlinks(project_dir)
    if loaded is None:
        # Without a trustworthy baseline, existing destination files may be
        # customized and missing projected files may be user deletions. A full
        # reset repairs both shapes, so keep the reset action available for the
        # complete affected set.
        customized_files = sorted(dest_files | dest_symlinks | mapping.keys())
        return {"customized": bool(customized_files), "customized_files": customized_files}

    manifest, _ = loaded
    customized = set(dest_symlinks)
    for rel in dest_files:
        entry = manifest.entries.get(rel)
        if entry is None:
            customized.add(rel)
            continue
        if entry.get("source") == "tombstone":
            customized.add(rel)
            continue
        try:
            dest = _ensure_dest_within(project_dir, rel)
            if sha256_file(dest) != entry.get("sha256"):
                customized.add(rel)
        except (OSError, ValueError):
            customized.add(rel)

    for rel in mapping:
        if rel in dest_files:
            continue
        # Any missing file still shipped by the current projection is a user
        # deletion, whether or not the manifest tracked the path yet.
        customized.add(rel)

    files = sorted(customized)
    return {"customized": bool(files), "customized_files": files}


def force_resync_profile(
    profile_dir: Path,
    project_dir: Path,
    content_mode: ContentMode,
    *,
    paths: Iterable[str] | None = None,
) -> dict:
    """Force-overwrite D from P and update the manifest, clearing tombstones.

    Used by the UI "restore built-in skill" button. ``paths=None`` means everything.
    ``paths`` are **logical paths** (e.g. ``CLAUDE.md``); the source paths are looked up internally by content_mode.
    """
    if not profile_dir.exists():
        raise ProfileMissingError(f"Profile dir not found: {profile_dir}")
    mapping = resolve_profile_files_for_mode(profile_dir, content_mode)
    if not mapping:
        raise ProfileEmptyError(f"Profile dir empty, likely deploy misconfig: {profile_dir}")

    target = {_normalize_profile_rel_path(rel) for rel in paths} if paths is not None else set(mapping)

    project_dir.mkdir(parents=True, exist_ok=True)

    with _project_lock(project_dir):
        if paths is None:
            return _full_reset_from_profile(profile_dir, project_dir, mapping, content_mode=content_mode)
        loaded = load_manifest(project_dir)
        if loaded is None:
            manifest, original_bytes = Manifest.empty(), None
        else:
            manifest, original_bytes = loaded

        stats = _new_stats()
        for rel in sorted(target):
            source_rel = mapping.get(rel)
            p = profile_dir / source_rel if source_rel else None
            if p is None or not p.is_file():
                logger.warning("force_resync skip missing profile file: %s", rel)
                continue
            try:
                _ensure_dest_within(project_dir, rel)
                d = project_dir / rel
                _safe_copy(p, d)
                sha = sha256_file(p)
                manifest.entries[rel] = _profile_active_entry(sha, p.stat().st_size)
                stats["created"] += 1
                stats["repaired"] += 1
            except ValueError as e:
                logger.warning("force_resync skip %s (escape guard): %s", rel, e)
                stats["errors"] += 1
            except OSError as e:
                logger.warning("force_resync skip %s: %s", rel, e)
                stats["errors"] += 1

        manifest.content_mode = content_mode
        save_manifest(project_dir, manifest, original_bytes)
        return stats
