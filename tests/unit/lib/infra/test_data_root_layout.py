"""Data root layout: pure derivation, zero I/O; deriving the data root from a project directory and the project directory from the data root are inverses."""

from __future__ import annotations

from pathlib import Path

import pytest

from lib.infra.data_root_layout import DataRootLayout

_ROOT = Path("/nonexistent/data")


def test_for_project_dir_recovers_the_layout_of_its_data_root() -> None:
    layout = DataRootLayout(_ROOT)
    assert DataRootLayout.for_project_dir(layout.projects_dir / "demo") == layout


def test_user_memory_dirs_are_per_user_inside_the_data_root() -> None:
    layout = DataRootLayout(_ROOT)
    alice = layout.user_memory_dir("alice")
    assert alice.is_relative_to(_ROOT)
    assert alice != layout.user_memory_dir("bob")


def test_derivation_does_no_io(tmp_path: Path) -> None:
    """Derivation creates no directory and does not require the directory to exist."""
    layout = DataRootLayout(tmp_path / "data")
    layout.user_memory_dir("default")
    _ = (layout.projects_dir, layout.global_assets_dir, layout.trial_runs_dir, layout.log_dir)
    assert not layout.root.exists()


@pytest.mark.parametrize("user_id", ["", ".", "..", "../other", "a/b", "a\\b", "\x00", "a\x00b", "C:", "iss:sub"])
def test_user_memory_dir_rejects_non_segment_user_id(user_id: str) -> None:
    """user_id directly forms the directory name; a non-single-segment value would let the directory escape the data root and widen the fence's allowed scope to any path;
    a path derived from a value containing NUL makes every filesystem call raise, so the fence would register an unusable directory;
    a value containing ``:`` forms a drive-relative path on Windows; the criterion is the intersection across all platforms.
    """
    with pytest.raises(ValueError, match="user_id"):
        DataRootLayout(_ROOT).user_memory_dir(user_id)
