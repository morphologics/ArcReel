"""Compression of reference upload copies.

At the single convergence point of all I2I / I2V / R2V generation (the ``MediaGenerator`` choke-point layer), before reference
images are base64-embedded into the request body, the **reference upload copy** (temporary bytes deleted after sending) gets:
uniform JPEG q92 + 4:4:4, baseline scaling + conditional pass-through, per-role handling (multi-image arrays go through the full
ladder; first/end frames are only re-encoded when over the byte limit and never downscaled), an aggregate pre-check against the
ultra-conservative generic ceiling via the step-down ladder, and a passive 413 fallback that continues down the ladder.

Only the upload copy is touched -- source asset files and generated output keep full quality (4K output is always 4K). The logic
is built on ``lib.infra.image_utils.compress_image_bytes``; the pure-function core is decoupled from disk writes for unit tests.

Design: ``docs/adr/0012-reference-compression-conservative-ceiling.md``.
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
from collections.abc import Generator
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from pathlib import Path

from PIL import Image

from lib.infra.image_utils import compress_image_bytes

# ── Conservative generic ceiling (ArcReel-side safety policy constant, not claiming any provider's real number; passive 413 self-correction) ──
# Same values as _DEFAULT_REFERENCE_*_MAX_BYTES in lib/config/service.py (unit tests assert they match).
DEFAULT_TOTAL_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_SINGLE_MAX_BYTES = 4 * 1024 * 1024

# Step-down ladder: resolution first, quality floor q80. step 0 = baseline (2048, q92); step >= len takes the floor.
_LADDER: tuple[tuple[int, int], ...] = (
    (2048, 92),
    (1536, 90),
    (1280, 90),
    (1024, 88),
)
_FLOOR: tuple[int, int] = (1024, 80)

# Uniform 4:4:4 chroma subsampling to keep the edges of sheets with text (avoids 4:2:0 colour bleed at text edges).
_SUBSAMPLING_444 = 0
_BASELINE_QUALITY = 92
# FRAME is never downscaled: use a long-edge limit far larger than any real image so compress_image_bytes never triggers resize.
_FRAME_NO_RESIZE_EDGE = 1_000_000

# step 0 conditional pass-through threshold: already JPEG, below this, and within size limits -> passed through as is, avoiding re-compressing reasonable small images.
_PASSTHROUGH_MAX_BYTES = 1 * 1024 * 1024

# Number of steps the ladder can step down (excluding the floor). The choke-point layer's passive 413 continuation uses it to tell whether the bottom is reached.
LADDER_STEPS = len(_LADDER)


class RefRole(Enum):
    """参考图角色，决定压缩策略。"""

    ARRAY = "array"
    # Single first/end frame: re-encode only when over bytes, never downscale (protects Sora pixel matching)
    FRAME = "frame"


@dataclass(frozen=True)
class PayloadLimits:
    """Request body limits (overridable per provider; default to the conservative generic ceiling)."""

    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES
    single_max_bytes: int = DEFAULT_SINGLE_MAX_BYTES


@dataclass
class ReferenceSpec:
    """Source of a reference image to compress."""

    source: Path
    role: RefRole
    provider_asset: bool = False


@dataclass
class CompressedRef:
    """Compressed (or passed-through) reference image, for the choke-point layer to build the request.

    path points to a temporary file deleted after sending, or (on pass-through) the original source path.
    """

    path: Path
    role: RefRole


class ReferencePayloadFloorError(RuntimeError):
    """User-visible hard error when a reference image still exceeds the limit at the compression floor.

    Structure mirrors ``lib.backends.image_backends.base.ImageCapabilityError`` (with ``.code`` + ``.params`` for the route layer's
    ``_t(code, **params)`` rendering), but ``code`` has a default -- this exception has only one code; both the active pre-check
    (still over at the floor) and exhausted passive 413 retries produce the same code.
    """

    def __init__(self, code: str = "ref_payload_floor_exceeded", **params) -> None:
        self.code = code
        self.params = params
        super().__init__(code)


def _ladder_params(step: int) -> tuple[int, int]:
    """Return (long-edge limit, quality) for step; out-of-range steps take the floor."""
    if 0 <= step < LADDER_STEPS:
        return _LADDER[step]
    return _FLOOR


def _image_meta(raw: bytes) -> tuple[str, int]:
    """Decode to get (uppercase format, long-edge pixels). The caller must ensure raw is decodable."""
    with Image.open(BytesIO(raw)) as img:
        fmt = (img.format or "").upper()
        w, h = img.size
        return fmt, max(w, h)


def compress_single_at_step(
    raw: bytes,
    role: RefRole,
    step: int,
    *,
    single_max_bytes: int,
) -> bytes:
    """Compress one reference image by role + step, returning JPEG (or passed-through original) bytes.

    - FRAME: never downscaled; re-encoded to JPEG q92/4:4:4 **only when over the single-image budget**, otherwise passed through
      as is -- no forced conversion by format (PNG etc.), to preserve first/end frame pixels as much as possible (ADR: must not
      worsen Sora pixel matching).
    - ARRAY: re-encoded to JPEG/4:4:4 at the ladder step (edge, q) for ``step``; when step==0 and the original is already JPEG +
      below the pass-through threshold + within size limits, passed through as is.
    """
    if role is RefRole.FRAME:
        if len(raw) <= single_max_bytes:
            return raw
        return compress_image_bytes(
            raw,
            max_long_edge=_FRAME_NO_RESIZE_EDGE,
            quality=_BASELINE_QUALITY,
            subsampling=_SUBSAMPLING_444,
        )

    edge, quality = _ladder_params(step)
    if step == 0 and len(raw) <= _PASSTHROUGH_MAX_BYTES:
        fmt, long_edge = _image_meta(raw)
        if fmt == "JPEG" and long_edge <= edge:
            return raw
    return compress_image_bytes(
        raw,
        max_long_edge=edge,
        quality=quality,
        subsampling=_SUBSAMPLING_444,
    )


def select_ladder_step(
    raws: list[bytes],
    roles: list[RefRole],
    limits: PayloadLimits,
    *,
    start_step: int = 0,
) -> tuple[int, list[bytes]]:
    """Step down from start_step one step at a time until "total <= total and each <= single", or the floor is reached.

    When a single image alone exceeds the total budget, the effective single-image limit = min(single, total).

    Returns:
        (landed_step, compressed_bytes). landed_step is the **actual landed step** (>= start_step) -- the active pre-check may
        drop to a deeper step than start_step due to byte limits, and the choke-point layer's passive 413 continuation must
        continue from it.
        Order and count are preserved: the returned list maps one-to-one to the input raws; no image is ever dropped.

    Raises:
        ReferencePayloadFloorError: still over the limit at the floor.



    Returns:

    Raises:
    """
    effective_single = min(limits.single_max_bytes, limits.total_max_bytes)
    step = max(start_step, 0)
    while True:
        compressed = [
            compress_single_at_step(raw, role, step, single_max_bytes=effective_single)
            for raw, role in zip(raws, roles, strict=True)
        ]
        total = sum(len(b) for b in compressed)
        # The single hard gate applies only to ARRAY: FRAME is never downscaled and stepping down is a no-op for it, so a frame over
        # single must not be floored by the active pre-check before the provider is called (the conservative ceiling is a guess; leave it to the passive 413 fallback).
        single_ok = all(
            len(b) <= effective_single for b, role in zip(compressed, roles, strict=True) if role is RefRole.ARRAY
        )
        if total <= limits.total_max_bytes and single_ok:
            return step, compressed
        if step >= LADDER_STEPS:
            raise ReferencePayloadFloorError()
        step += 1


def _try_read_image(source: Path) -> bytes | None:
    """Read local decodable image bytes; non-local file / unreadable / undecodable all return None (left to pass-through).

    Uses ``load()`` for full decoding instead of ``verify()`` -- the latter lets truncated images through (valid header, incomplete
    pixels), so the subsequent full decode in ``compress_image_bytes`` would raise ValueError out of the choke-point layer, breaking
    the invariant "compression is an optimization and must not make a call that would otherwise work fail in the compression
    layer". Truncated/undecodable -> pass the original path through back to the backend.
    """
    try:
        if not source.is_file():
            return None
        raw = source.read_bytes()
        with Image.open(BytesIO(raw)) as img:
            img.load()
            for index in range(1, getattr(img, "n_frames", 1)):
                img.seek(index)
                img.load()
        return raw
    except Exception:
        return None


@contextlib.contextmanager
def compressed_reference_payload(
    specs: list[ReferenceSpec],
    *,
    limits: PayloadLimits,
    start_step: int = 0,
) -> Generator[tuple[int, list[CompressedRef]]]:
    """Compress reference images into temporary files, yield (landed_step, refs), and clean up the temporary files on exit.

    Non-local / undecodable sources (should not happen in theory -- every backend already calls read_bytes() on references, proving
    a reference must be a local file; but edge cases like URL/data-URI/corrupt files) skip compression and pass the original path
    through, never raising -- compression is an optimization and must not make a call that would otherwise work fail in the
    compression layer.

    Pass-through items do not count toward select_ladder_step's byte budget (unreadable, cannot be measured); the ladder runs only
    on the compressible subset. But this function merges pass-through items and compressed tempfiles back into the full list by

    Pass-through items (compress returns the same object as the input, not re-encoded) always use the **original source path**,
    no temporary copy: saves a copy, avoids a MIME mismatch from PNG bytes landing in a .jpg suffix, and keeps maximum fidelity
    (FRAME pixel matching). Re-encoded items are written to temporary files whose names **keep the source stem** (e.g.

    The yielded landed_step is select_ladder_step's actual landed step -- the passive 413 continuation must continue from it
    (otherwise off-by-step).
    """
    compressible_indices: list[int] = []
    compressible_raws: list[bytes] = []
    compressible_roles: list[RefRole] = []
    for i, spec in enumerate(specs):
        raw = None if spec.provider_asset else _try_read_image(spec.source)
        if raw is None:
            continue
        compressible_indices.append(i)
        compressible_raws.append(raw)
        compressible_roles.append(spec.role)

    landed_step, compressed_bytes = select_ladder_step(
        compressible_raws,
        compressible_roles,
        limits,
        start_step=start_step,
    )

    temp_root: Path | None = None
    try:
        by_index: dict[int, CompressedRef] = {}
        for k, (idx, data) in enumerate(zip(compressible_indices, compressed_bytes, strict=True)):
            spec = specs[idx]
            if data is compressible_raws[k]:
                by_index[idx] = CompressedRef(path=Path(spec.source), role=spec.role)
                continue
            # Re-encoded: write a temporary file, in per-idx subdirectories to avoid name clashes; the file name keeps the source stem to preserve the reference image name.
            if temp_root is None:
                temp_root = Path(tempfile.mkdtemp(prefix="refcomp-"))
            sub = temp_root / str(idx)
            sub.mkdir()
            tmp_path = sub / f"{Path(spec.source).stem}.jpg"
            tmp_path.write_bytes(data)
            by_index[idx] = CompressedRef(path=tmp_path, role=spec.role)

        merged: list[CompressedRef] = []
        for i, spec in enumerate(specs):
            ref = by_index.get(i)
            if ref is None:
                # Non-local / undecodable pass-through item: keep the original path, hand back to the backend for the old behaviour.
                ref = CompressedRef(path=Path(spec.source), role=spec.role)
            merged.append(ref)

        yield landed_step, merged
    finally:
        if temp_root is not None:
            # temporary directory for reference image compression
            shutil.rmtree(temp_root, ignore_errors=True)  # hard-delete: temp -- 参考图压缩的临时目录
