"""Onboarding state APIs.

The "seen" markers of the first-use onboarding. Deliberately separate from `/system/config`: that route is the
read/write allowlist of the config panel, and onboarding markers are neither user-configurable items nor something
the config page's batch reads/writes should carry along.

Scope: the endpoints are designed with "the current user's onboarding state" semantics, with identity resolved via
       `get_current_user`; today the markers themselves live in the instance-level `SystemSetting` (open-source
       single-user form). When multi-user support arrives, replace the read/write backend below; the endpoint
       contract stays the same.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from lib.config.service import ConfigService
from lib.db import get_async_session
from server.dependencies import get_config_service

router = APIRouter()

ONBOARDING_SEEN_KEY = "onboarding_seen"


class OnboardingStatusResponse(BaseModel):
    seen: bool


async def _read_seen(svc: ConfigService) -> bool:
    return await svc.get_setting(ONBOARDING_SEEN_KEY) == "true"


@router.get("/onboarding/status", response_model=OnboardingStatusResponse)
async def get_onboarding_status(
    svc: Annotated[ConfigService, Depends(get_config_service)],
) -> OnboardingStatusResponse:
    """引导是否已看过。未设置视为未看过 —— 前端据此决定是否自动弹出。"""
    return OnboardingStatusResponse(seen=await _read_seen(svc))


@router.post("/onboarding/seen", response_model=OnboardingStatusResponse)
async def mark_onboarding_seen(
    svc: Annotated[ConfigService, Depends(get_config_service)],
    session: AsyncSession = Depends(get_async_session),
) -> OnboardingStatusResponse:
    """标记引导已看过。幂等 —— 跳过/看完/关闭三条退出路径都打到这里。"""
    await svc.set_setting(ONBOARDING_SEEN_KEY, "true")
    await session.commit()
    return OnboardingStatusResponse(seen=True)
