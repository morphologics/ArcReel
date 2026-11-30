"""Up/down migration tests for Alembic split_default_image_backend_setting."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa

from alembic import command

PROJECT_ROOT = Path(__file__).resolve().parents[5]

# This file only covers the split migration itself and stops at that revision; later revisions converge the two
# buckets back into the default layer.
_SPLIT_REVISION = "5b87accc10dd"


def _sync_engine(db_path: Path) -> sa.Engine:
    return sa.create_engine(f"sqlite:///{db_path}")


def test_upgrade_copies_legacy_setting_to_two_new_keys(alembic_cfg):
    """Setup: write the old default_image_backend; run the migration; verify the two new keys have the same value."""
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, "eedf0aa985e6")

    engine = _sync_engine(db_path)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO system_setting (key, value, updated_at) "
                "VALUES ('default_image_backend', 'openai/gpt-image-1', CURRENT_TIMESTAMP)"
            )
        )

    command.upgrade(cfg, _SPLIT_REVISION)

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT key, value FROM system_setting WHERE key IN "
                "('default_image_backend', 'default_image_backend_t2i', 'default_image_backend_i2i')"
            )
        ).fetchall()
    settings = {r.key: r.value for r in rows}
    assert settings.get("default_image_backend_t2i") == "openai/gpt-image-1"
    assert settings.get("default_image_backend_i2i") == "openai/gpt-image-1"
    assert settings.get("default_image_backend") == "openai/gpt-image-1"


def test_upgrade_preserves_already_set_new_keys(alembic_cfg):
    """Setup: the old default_image_backend and _t2i both exist; the migration must not overwrite _t2i."""
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, "eedf0aa985e6")

    engine = _sync_engine(db_path)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO system_setting (key, value, updated_at) "
                "VALUES ('default_image_backend', 'openai/legacy', CURRENT_TIMESTAMP), "
                "('default_image_backend_t2i', 'openai/already-set', CURRENT_TIMESTAMP)"
            )
        )

    command.upgrade(cfg, _SPLIT_REVISION)

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT key, value FROM system_setting WHERE key IN "
                "('default_image_backend_t2i', 'default_image_backend_i2i')"
            )
        ).fetchall()
    settings = {r.key: r.value for r in rows}
    # _t2i exists -> not overwritten
    assert settings.get("default_image_backend_t2i") == "openai/already-set"
    # _i2i does not exist -> filled with the legacy value
    assert settings.get("default_image_backend_i2i") == "openai/legacy"


def test_upgrade_no_op_when_no_legacy(alembic_cfg):
    """Setup: no old default_image_backend written; the migration should have no side effects."""
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, _SPLIT_REVISION)

    engine = _sync_engine(db_path)
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT key FROM system_setting WHERE key IN "
                "('default_image_backend', 'default_image_backend_t2i', 'default_image_backend_i2i')"
            )
        ).fetchall()
    assert rows == []


def test_downgrade_drops_only_new_keys(alembic_cfg):
    cfg, db_path = alembic_cfg
    command.upgrade(cfg, _SPLIT_REVISION)

    engine = _sync_engine(db_path)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO system_setting (key, value, updated_at) "
                "VALUES ('default_image_backend', 'openai/legacy', CURRENT_TIMESTAMP), "
                "('default_image_backend_t2i', 'openai/t2i', CURRENT_TIMESTAMP), "
                "('default_image_backend_i2i', 'openai/i2i', CURRENT_TIMESTAMP)"
            )
        )

    command.downgrade(cfg, "eedf0aa985e6")

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT key FROM system_setting WHERE key IN "
                "('default_image_backend', 'default_image_backend_t2i', 'default_image_backend_i2i')"
            )
        ).fetchall()
    keys = {r.key for r in rows}
    assert keys == {"default_image_backend"}
