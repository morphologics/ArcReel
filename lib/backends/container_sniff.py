"""Container detection of bytes on disk: reads only the file header, not the extension.

Artifact file names are assigned by the persisting layer (the final cut's canonical ``.mp4`` resource path, trial run
``artifact.mp4`` / ``artifact.png``), while the real container is decided by the provider's export settings; when the
two don't match, declaring MIME by extension would make the browser decode with the wrong type. So "what container are
these bytes" is answered in one place by this module: there is only one copy of the magic numbers, referenced by both
the post-write container check and the MIME of the artifact read endpoint, so there aren't two tables where adding a
container updates only one side.

Division of labour with :mod:`lib.backends.data_uri`: that one answers "what MIME should this asset declare in an
outbound request body", hence its GIF / HEIC and extension-fallback compatibility rules; this module only recognizes the
few containers of final cuts and storyboard images, and says so when it can't recognize something.
"""

from __future__ import annotations

from collections.abc import Mapping

#: Number of header bytes read to determine the container: enough to reach the second magic of ``RIFF....WEBP`` and the major brand of ``ftyp``.
CONTAINER_HEAD_BYTES = 12

#: ISO BMFF major brands that are still images, not videos.
#:
#: It recognizes this side rather than a "video brand allowlist": video brands are an open set (``isom`` / ``iso2`` /
#: ``mp41`` / ``mp42`` / ``avc1`` / ``qt`` / ``M4V`` / ``dash`` …, with exporters still adding more), and an allowlist would
#: judge legitimate videos as unrecognized -- worse than missing a HEIC. The brand-to-MIME mapping reuses the existing one in
#: ``data_uri._image_mime_from_bytes``.
#:
_ISO_BMFF_IMAGE_BRANDS: Mapping[bytes, str] = {
    b"heic": "image/heic",
    b"heix": "image/heic",
    b"hevc": "image/heic",
    b"hevx": "image/heic",
    b"mif1": "image/heif",
    b"msf1": "image/heif",
    b"avif": "image/avif",
    b"avis": "image/avif",
}


def sniff_container(head: bytes) -> str | None:
    """The container MIME for this file header; ``None`` if unrecognized.

    ``ftyp`` (at byte offset 4–8) only says "this is the ISO BMFF family", which still images like HEIC / AVIF share, so
    they must be picked out by major brand -- otherwise a HEIC under a ``.mp4`` name would pass as a video. All other brands
    give ``video/mp4``: the brands of ``.mov`` and ``.m4v`` are written differently by different vendors, and on the playback
    side they go the same way as ``.mp4``; an allowlist would only judge legitimate videos as unrecognized.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return _ISO_BMFF_IMAGE_BRANDS.get(head[8:12], "video/mp4")
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None
