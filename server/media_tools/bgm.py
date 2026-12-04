"""BGM entry data model and summary rendering (shared by ``get_timeline(view=bgm)``)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class BgmListItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    duration: float


def bgm_list_summary(items: tuple[BgmListItem, ...]) -> str:
    if not items:
        return "The project has no BGM yet; the creator uploads BGM on the BGM track in the edit view"
    return "\n".join(f"- {item.id}「{item.name}」{item.duration} 秒" for item in items)


__all__ = ["BgmListItem", "bgm_list_summary"]
