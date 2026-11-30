"""Reproduce the production auth wiring when a router test assembles its own FastAPI().

``server/app.py`` mounts ``dependencies=[Depends(get_current_user)]`` on protected routers,
so endpoint signatures no longer declare ``CurrentUser``. A mini app that skips this layer
tests an app without auth: most cases bypass auth via ``dependency_overrides`` and so do
not fail; only the cases that assert 401 expose it.
"""

from fastapi import Depends, FastAPI

from server.auth import CurrentUserInfo, get_current_user

AUTH_DEPENDENCIES = [Depends(get_current_user)]


def override_auth(app: FastAPI) -> None:
    """Let the mini app's auth through, as if the test user were logged in.

    For cases that do not care about auth and only test business behavior; do not call it
    in cases that assert 401.
    """
    app.dependency_overrides[get_current_user] = lambda: CurrentUserInfo(id="default", sub="testuser", role="admin")
