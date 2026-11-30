"""Content digest primitives: the single sha256 implementation for file bytes and canonical JSON.

Artifact manifests, bases, checkpoints and profile materialization all need the same digest for "the same content";
scattered implementations let the definition drift silently (chunk size, prefix, whether length is included). This
module only provides minimal primitives; semantic policy (e.g. with or without the ``sha256-v1:`` prefix, whether to
include file length) is expressed by thin wrappers; the byte-reading and hashing loop exists only here.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

# Digest algorithm tag: digest strings with this prefix appear in artifact manifests, bases and project revision numbers, persisted across processes.
HASH_ALGORITHM = "sha256-v1"
CONTENT_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
PREFIXED_DIGEST_RE = re.compile(r"sha256-v1:[0-9a-f]{64}\Z")
OPTIONAL_PREFIXED_DIGEST_PATTERN = rf"^(?:{HASH_ALGORITHM}:)?[0-9a-f]{{64}}$"

# Streaming read granularity: large files are not loaded into memory whole; the value only affects the number of I/Os, not the digest.
CHUNK_BYTES = 1024 * 1024


def prefixed(hexdigest: str) -> str:
    """Wrap a bare hexdigest into an algorithm-prefixed digest string."""

    return f"{HASH_ALGORITHM}:{hexdigest}"


def unprefixed(digest: str) -> str:
    """Strip a valid algorithm prefix to get the bare hexdigest; input without a valid prefix is returned as is, and the caller's comparison judges it a mismatch."""

    if PREFIXED_DIGEST_RE.match(digest):
        return digest[len(HASH_ALGORITHM) + 1 :]
    return digest


def digest_stream(
    read: Callable[[int], bytes],
    *,
    collect_content: bool = False,
) -> tuple[str, int, bytes | None]:
    """Consume ``read`` chunk by chunk until EOF, return (hexdigest, byte count, optional raw bytes).

    ``read`` lets the caller bring its own byte source -- an open file object or a raw fd both work, so callers that need
    extra checks during the read (e.g. fd version comparison) don't have to rewrite the hashing loop.
    """

    digest = hashlib.sha256()
    size = 0
    chunks: list[bytes] | None = [] if collect_content else None
    for chunk in iter(lambda: read(CHUNK_BYTES), b""):
        digest.update(chunk)
        size += len(chunk)
        if chunks is not None:
            chunks.append(chunk)
    return digest.hexdigest(), size, b"".join(chunks) if chunks is not None else None


class TextModeDigest:
    """Streaming reproduction of the sha256 obtained when the Windows C runtime reads the same bytes in text mode: CRLF folds to LF, reading stops at the first 0x1A.

    Fed chunk by chunk via ``update``; a ``\\r`` at a chunk boundary is held until the next chunk decides whether to fold,
    so the result matches a whole read.
    """

    def __init__(self) -> None:
        self._digest = hashlib.sha256()
        self._pending_cr = False
        self._truncated = False

    def update(self, chunk: bytes) -> None:
        if self._truncated or not chunk:
            return
        if self._pending_cr:
            chunk = b"\r" + chunk
            self._pending_cr = False
        head, delimiter, _rest = chunk.partition(b"\x1a")
        if delimiter:
            self._truncated = True
        elif head.endswith(b"\r"):
            head = head[:-1]
            self._pending_cr = True
        self._digest.update(head.replace(b"\r\n", b"\n"))

    def hexdigest(self) -> str:
        digest = self._digest.copy()
        if self._pending_cr:
            digest.update(b"\r")
        return digest.hexdigest()


# Capacity limit (entry count) of the file digest cache. Each entry only stores a 64-char digest and size; when full, the least recently used entry is evicted.
# Estimate: worst-case file count of 90 storyboard-mode episodes × about 250 bytes per entry; 65536 entries is about 16MB, so sequential scans don't keep flushing it.
FILE_DIGEST_CACHE_CAPACITY = 65536
# Freshly written files are not cached: when mtime is within this window of "read done", another write at the same
# timestamp may change no stat identity field (timestamp precision on coarse file systems can be milliseconds to 2
# seconds), and the cache would treat "written twice" as "unchanged". Only files hashed after the window are cached;
# reads within the window hash as usual.
FILE_DIGEST_RACY_WINDOW_NS = 3_000_000_000

# These errno values at stat time mean there is no readable regular file at the path (same errnos ``Path.is_file`` ignores).
_ABSENT_PATH_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})

#: Stat identity of a file: (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns).
FileIdentity = tuple[int, int, int, int, int]


def file_identity(file_stat: os.stat_result) -> FileIdentity:
    """Key of the file digest cache: device, inode, size, nanosecond mtime, and the change time.

    YouReel (2026-11-29): the change time (ctime) is part of the key. It is set when a file is created and cannot be
    copied from another file, unlike mtime: exports copy projects into temporary folders keeping mtimes and delete them,
    zip extraction gives every file the archive's timestamp, and a new file that reuses a deleted file's inode with the
    same size and mtime otherwise got that file's digest (an export claimed a neighbouring shot's subtitle digest; see
    tests/unit/lib/infra/test_file_digest_cache_inode_reuse.py). On non-POSIX systems ctime is a creation time; 0 there.

    文件摘要缓存的键：设备、inode、大小、纳秒 mtime。"""

    changed_ns = file_stat.st_ctime_ns if os.name == "posix" else 0
    return file_stat.st_dev, file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns, changed_ns


def file_version(identity: FileIdentity) -> str:
    """Opaque stat identity shared by speculative reads and the event stream."""
    return "-".join(format(part, "x") for part in identity)


class _FileDigestCache:
    """In-process, capacity-limited file digest cache (LRU); thread-safe, callers may fetch digests in worker threads."""

    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._entries: OrderedDict[FileIdentity, str] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, identity: FileIdentity) -> str | None:
        with self._lock:
            hexdigest = self._entries.get(identity)
            if hexdigest is not None:
                self._entries.move_to_end(identity)
            return hexdigest

    def put(self, identity: FileIdentity, hexdigest: str) -> None:
        with self._lock:
            self._entries[identity] = hexdigest
            self._entries.move_to_end(identity)
            while len(self._entries) > self._capacity:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_FILE_DIGEST_CACHE = _FileDigestCache(FILE_DIGEST_CACHE_CAPACITY)


def cached_file_digest(file_stat: os.stat_result) -> str | None:
    """Get the cached content digest by stat identity; return ``None`` if the identity is unknown or changed."""

    return _FILE_DIGEST_CACHE.get(file_identity(file_stat))


def remember_file_digest(file_stat: os.stat_result, hexdigest: str) -> None:
    """Record a hash result whose stat was identical before and after the read; files with too recent an mtime are not cached (see ``FILE_DIGEST_RACY_WINDOW_NS``).

    ``file_stat`` must be taken before the read starts, and the caller has confirmed the identity is unchanged after the
    read finished.
    """

    if time.time_ns() - file_stat.st_mtime_ns < FILE_DIGEST_RACY_WINDOW_NS:
        return
    _FILE_DIGEST_CACHE.put(file_identity(file_stat), hexdigest)


def reset_file_digest_cache_for_tests() -> None:
    """Clear the file digest cache (for test isolation)."""

    _FILE_DIGEST_CACHE.clear()


def sha256_file_with_size(path: Path) -> tuple[str, int]:
    """Streaming file digest and byte count; raises ``FileNotFoundError`` when the path is not a regular file.

    The digest is cached by stat identity (device, inode, size, nanosecond mtime): unchanged identity reuses it directly,
    changed identity rehashes. The digest value is always the content hash; copies, imports and restores that change mtime
    trigger only one recompute, and the same content gives the same digest.
    """

    try:
        file_stat = path.stat()
    except OSError as exc:
        # Same definition as ``Path.is_file``: path missing, parent not a directory, symlink loop count as absent;
        # other errors such as missing permission are raised as usual, not disguised as "file does not exist".
        if exc.errno in _ABSENT_PATH_ERRNOS:
            raise FileNotFoundError(path) from None
        raise
    if not stat.S_ISREG(file_stat.st_mode):
        raise FileNotFoundError(path)
    cached = cached_file_digest(file_stat)
    if cached is not None:
        return cached, file_stat.st_size
    with path.open("rb") as handle:
        opened_stat = os.fstat(handle.fileno())
        hexdigest, size, _ = digest_stream(handle.read)
        completed_stat = os.fstat(handle.fileno())
    if (
        file_identity(opened_stat) == file_identity(completed_stat)
        and opened_stat.st_ctime_ns == completed_stat.st_ctime_ns
    ):
        remember_file_digest(opened_stat, hexdigest)
    return hexdigest, size


def sha256_file(path: Path) -> str:
    """Bare hexdigest of the file content."""

    return sha256_file_with_size(path)[0]


def prefixed_sha256_file(path: Path) -> str:
    """File content digest, with algorithm prefix."""

    return prefixed(sha256_file(path))


def canonical_json(value: object, *, allow_nan: bool = True) -> str:
    """Canonical JSON serialization: key order and whitespace don't affect the result, only semantic changes do.

    ``allow_nan`` decides how non-finite floats (NaN / Infinity) are treated: artifact bases and the like require input
    any JSON implementation can reproduce exactly, so they are rejected; project and script snapshots keep the ``json``
    default of accepting them, so a file ``json.loads`` can read never fails to yield a revision number.
    """

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=allow_nan)


def canonical_json_bytes(value: object, *, allow_nan: bool = True) -> bytes:
    """UTF-8 bytes of canonical JSON, for callers that need both a digest and the retained original text."""

    return canonical_json(value, allow_nan=allow_nan).encode("utf-8")


def canonical_json_digest(value: object, *, allow_nan: bool = True) -> str:
    """Bare hexdigest of canonical JSON."""

    return hashlib.sha256(canonical_json_bytes(value, allow_nan=allow_nan)).hexdigest()


def prefixed_canonical_json_digest(value: object, *, allow_nan: bool = True) -> str:
    """Canonical JSON digest, with algorithm prefix."""

    return prefixed(canonical_json_digest(value, allow_nan=allow_nan))


__all__ = [
    "CHUNK_BYTES",
    "CONTENT_DIGEST_RE",
    "FILE_DIGEST_CACHE_CAPACITY",
    "FILE_DIGEST_RACY_WINDOW_NS",
    "HASH_ALGORITHM",
    "PREFIXED_DIGEST_RE",
    "FileIdentity",
    "cached_file_digest",
    "canonical_json",
    "canonical_json_bytes",
    "canonical_json_digest",
    "digest_stream",
    "file_identity",
    "prefixed",
    "prefixed_canonical_json_digest",
    "prefixed_sha256_file",
    "remember_file_digest",
    "reset_file_digest_cache_for_tests",
    "sha256_file",
    "sha256_file_with_size",
    "unprefixed",
]
