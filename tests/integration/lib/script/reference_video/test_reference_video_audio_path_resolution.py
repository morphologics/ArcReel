"""Normalized resolution of ``resolve_reference_audio_paths``: real file system I/O, so it is split into its own file
apart from ``tests/unit/lib/script/reference_video/test_reference_video_prompt_render.py`` -- the tier is decided by
the directory, and one file cannot hold two tiers.
"""

from __future__ import annotations

import unicodedata

from lib.script.reference_video.prompt_render import resolve_reference_audio_paths

_NAME_NFC = unicodedata.normalize("NFC", "Hiếu")
_NAME_NFD = unicodedata.normalize("NFD", "Hiếu")


def test_resolve_reference_audio_paths_keys_are_normalized_for_binding(tmp_path):
    """The keys of ``resolve_reference_audio_paths`` are compared directly with ``audio_ready`` and speakers: if the asset
    table is stored as NFD and returned unchanged, the two sides of the binding check differ in form and the audio is
    silently judged unavailable.
    """
    refs_audio = tmp_path / "characters" / "refs_audio"
    refs_audio.mkdir(parents=True)
    (refs_audio / "x.wav").write_bytes(b"RIFF")
    project = {"characters": {_NAME_NFD: {"reference_audio": "characters/refs_audio/x.wav"}}}

    resolved = resolve_reference_audio_paths(project, tmp_path)

    assert set(resolved) == {_NAME_NFC}
