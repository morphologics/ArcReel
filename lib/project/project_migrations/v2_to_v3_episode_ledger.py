"""v2->v3 migration: version stamp for the episode ledger.

Only writes schema_version; episodes content is left byte-for-byte unchanged. Episode entries of v2 projects have no
position record (source_range); ledger coordinates bind to specific source content, and coordinates mechanically
reverse-derived aren't good enough to carry the rebuild duty of "split adjustment" -- after upgrade these episodes
are consumed as usual (script / media / status / export don't look at position records); to replan, do one full
reset (``reset_episode_planning``) to enter the new mechanism.
"""

from __future__ import annotations

from pathlib import Path

from lib.infra.json_io import atomic_write_json, load_json


def migrate_v2_to_v3(project_dir: Path) -> None:
    """v2->v3 file-level migration. A single atomic write, naturally crash-retryable (either old value or new value, no
    half state).
    """
    pj = project_dir / "project.json"
    if not pj.exists():
        return
    data = load_json(pj)
    # int-normalize the same way as the runner's version read: historical project.json may store a string version number
    if int(data.get("schema_version") or 0) >= 3:
        return
    data["schema_version"] = 3
    atomic_write_json(pj, data)
