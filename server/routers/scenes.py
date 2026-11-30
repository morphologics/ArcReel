"""Scene management routes (CRUD generated uniformly by _asset_router_factory)."""

from lib.project.project_manager import get_project_manager
from server.routers._asset_router_factory import build_asset_router

# late-binding required: tests replace the module attribute via monkeypatch.setattr(scenes, "get_project_manager",
# ...)
router = build_asset_router(asset_type="scene", pm_getter=lambda: get_project_manager())
