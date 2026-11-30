"""Shared mapping from rejected episode source registration (``EpisodeSourceError``) to HTTP responses.

The registration commands surface from three routers: ``files`` (upload, delete source files), ``projects`` (filling
in the episode source on the episode page) and ``episodes_view`` (handling unregistered files); the same reason code
gives the same status code and message on every endpoint.
"""

from fastapi import HTTPException

from lib.episode.episode_source_commands import EpisodeSourceError
from server.i18n import Translator

_STATUS: dict[str, int] = {
    "source_file_not_found": 404,
    "episode_not_found": 404,
    "source_file_registered": 409,
    "episode_source_present": 409,
    "episode_source_derived": 409,
    "episode_source_symlink": 409,
    "source_kind_not_applicable": 409,
    "source_changed_outside": 409,
}


def episode_source_http_error(
    exc: EpisodeSourceError, _t: Translator, *, episode: int | None = None, filename: str | None = None
) -> HTTPException:
    """The ``HTTPException`` for an ``EpisodeSourceError``; unregistered reason codes fall to 422 as unacceptable
    content.
    """
    key = "episode_source_episode_not_found" if exc.code == "episode_not_found" else exc.code
    params = {name: value for name, value in (("episode", episode), ("filename", filename)) if value is not None}
    return HTTPException(status_code=_STATUS.get(exc.code, 422), detail=_t(key, **params))


__all__ = ["episode_source_http_error"]
