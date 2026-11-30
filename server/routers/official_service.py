"""Official service settings API: master switch, market page first-notice flag, and instance ID reset.

Separate from ``/system/config``: the switch takes effect immediately from the settings page and the market page
notice bar, without going through the config panel's draft save. When the official service URL is empty,
``available`` is false and the switch stores its value but has no effect.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from lib.market.official_service import OfficialServiceGateway, OfficialServiceState, get_official_service_gateway

router = APIRouter(prefix="/official-service", tags=["Official Service"])

Gateway = Annotated[OfficialServiceGateway, Depends(get_official_service_gateway)]


class OfficialServiceStateResponse(BaseModel):
    available: bool
    #: URL is non-empty and the master switch is on; when false, the frontend shows no official service elements.
    enabled: bool
    notice_seen: bool
    instance_id: str | None


class UpdateOfficialServiceRequest(BaseModel):
    enabled: bool | None = None
    notice_seen: bool | None = None


def _response(state: OfficialServiceState) -> OfficialServiceStateResponse:
    return OfficialServiceStateResponse(
        available=state.available, enabled=state.enabled, notice_seen=state.notice_seen, instance_id=state.instance_id
    )


@router.get("", response_model=OfficialServiceStateResponse)
async def get_official_service(gateway: Gateway) -> OfficialServiceStateResponse:
    return _response(await gateway.state())


@router.patch("", response_model=OfficialServiceStateResponse)
async def update_official_service(body: UpdateOfficialServiceRequest, gateway: Gateway) -> OfficialServiceStateResponse:
    return _response(await gateway.update(enabled=body.enabled, notice_seen=body.notice_seen))


@router.post("/instance-id/reset", response_model=OfficialServiceStateResponse)
async def reset_instance_id(gateway: Gateway) -> OfficialServiceStateResponse:
    """删除实例标识；下次请求官方服务时生成新的，与此前的上报和评分不再关联。"""
    return _response(await gateway.reset_instance_id())
