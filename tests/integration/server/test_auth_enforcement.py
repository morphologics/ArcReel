"""Auth coverage tests.

Enumerate all API operations from ``app.openapi()`` and send an unauthenticated request to each to prove 401 -
auth requirements are declared in the router registration block of ``server/app.py``; missing one line leaves
a whole router naked, and this is where that is found.

Endpoints in the exemption list skip that traversal, so each has a separate positive assertion proving it is
not unguarded: public endpoints assert anonymous reachability, self-authenticating endpoints assert that
anonymous requests are still refused.
"""

import os
import re
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import server.auth as auth_module

# Anonymously reachable: the login entry is the prerequisite for getting a token; static media load via
# <img src> / <video src>.
PUBLIC_OPERATIONS = frozenset(
    {
        "GET /health",
        "GET /api/v1/auth/status",
        "POST /api/v1/auth/token",
        "GET /api/v1/files/{project_name}/{path}",
        "GET /api/v1/global-assets/{asset_type}/{filename}",
    }
)

# Self-authenticating: native browser download navigation cannot carry an Authorization header, so the
# endpoint checks a short-lived download token.
SELF_AUTH_OPERATIONS = frozenset(
    {
        "GET /api/v1/projects/{name}/export",
        "GET /api/v1/projects/{project_name}/edit-timelines/{timeline_id}/jianying-draft/download",
    }
)

EXEMPT_OPERATIONS = PUBLIC_OPERATIONS | SELF_AUTH_OPERATIONS

# SSE endpoints use an ordinary protected router, consumed by the frontend via fetch with an Authorization
# header; session credentials are not accepted as a query param, see docs/adr/0071.
SSE_PATHS = (
    "/api/v1/projects/demo/assistant/sessions/s1/entries/stream",
    "/api/v1/projects/demo/assistant/sessions/s1/stream",
    "/api/v1/projects/demo/events/stream",
)

# Probe endpoint verifying "let through": protected, and its handler only reads in-process constants. Keep this
# property when changing the endpoint - depending on state set up by the lifespan, such as the database, would
# make these two cases fail with 500 in a clean environment, masking the auth conclusion.
_PROBE_ENDPOINT = "/api/v1/custom-providers/endpoints"

# All operation fields of an OpenAPI Path Item. Listing them all rather than just the common ones leaves no gap
# in the promise "new routes are included automatically" - missing one method would silently skip that
# method's endpoints instead of failing.
_HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_PARAM_RE = re.compile(r"\{([^}]+)\}")
# Path parameter placeholder values: auth runs before parameter validation, so the values only need to form a
# valid URL.
_PARAM_PLACEHOLDERS = {"path": "x/y.png"}


# Module scope: the whole file shares one auth environment; private caches are cleared on entry and exit so
# other test modules are not polluted.
@pytest.fixture(scope="module", autouse=True)
def auth_env():
    auth_module._cached_token_secret = None
    auth_module._cached_password_hash = None
    with patch.dict(
        os.environ,
        {
            "AUTH_ENABLED": "true",
            "AUTH_USERNAME": "testuser",
            "AUTH_PASSWORD": "testpass",
            "AUTH_TOKEN_SECRET": "test-auth-coverage-secret-key-at-least-32-bytes",
        },
    ):
        yield
    auth_module._cached_token_secret = None
    auth_module._cached_password_hash = None


@pytest.fixture(scope="module")
def auth_coverage_client():
    from server.app import app

    # No lifespan (no with): auth dependencies only read env vars and JWT, and routes and openapi are ready at
    # import time.
    # Running the lifespan would drag in DB migration, worker startup and sandbox probing, unrelated to what this
    # file verifies, and would make the results depend on whether the host can create unprivileged user namespaces.
    return TestClient(app, raise_server_exceptions=False)


def _fill(path: str) -> str:
    return _PARAM_RE.sub(lambda m: _PARAM_PLACEHOLDERS.get(m.group(1), "1"), path)


def _all_operations() -> list[str]:
    """All API operations, in the form ``"GET /api/v1/providers"``.

    Uses the public ``app.openapi()`` rather than route objects - ``include_router`` mounts lazy wrappers, and
    expanding them would touch FastAPI internals. The cost is that ``include_in_schema=False`` endpoints are
    not covered.
    """
    from server.app import app

    spec = app.openapi()
    return [f"{m.upper()} {path}" for path, ops in spec["paths"].items() for m in ops if m in _HTTP_METHODS]


def test_every_protected_endpoint_rejects_anonymous(auth_coverage_client):
    """Operations outside the exemption list: requests without a token always get 401."""
    operations = _all_operations()
    assert len(operations) > 100, "枚举结果异常，覆盖断言会变成空跑"

    unprotected = []
    for op in operations:
        if op in EXEMPT_OPERATIONS:
            continue
        method, path = op.split(" ", 1)
        resp = auth_coverage_client.request(method, _fill(path), json={})
        if resp.status_code != 401:
            unprotected.append(f"{op} -> {resp.status_code}")

    assert not unprotected, "以下端点未被认证保护：\n" + "\n".join(sorted(unprotected))


def test_exempt_operations_are_registered():
    """The exemption list contains no renamed or deleted endpoints - stale entries would mislead people into
    thinking something is still intentionally open.
    """
    stale = EXEMPT_OPERATIONS - set(_all_operations())
    assert not stale, f"豁免清单引用了不存在的操作：{sorted(stale)}"


def test_public_endpoints_stay_reachable(auth_coverage_client):
    """Public endpoints are not hit by router-level dependencies by mistake."""
    assert auth_coverage_client.get("/health").status_code == 200
    assert auth_coverage_client.get("/api/v1/auth/status").status_code == 200
    assert (
        auth_coverage_client.post(
            "/api/v1/auth/token",
            data={"username": "testuser", "password": "testpass"},
        ).status_code
        == 200
    )
    # Static media: 404 when the project does not exist, not 401.
    assert auth_coverage_client.get("/api/v1/files/demo/x.png").status_code != 401
    assert auth_coverage_client.get("/api/v1/global-assets/characters/x.png").status_code != 401


def _login_token(client: TestClient) -> str:
    return client.post(
        "/api/v1/auth/token",
        data={"username": "testuser", "password": "testpass"},
    ).json()["access_token"]


@pytest.mark.parametrize("path", SSE_PATHS)
def test_sse_endpoints_reject_query_token(auth_coverage_client, path):
    """A long-lived session JWT must not subscribe to the event stream via ?token=: 401 even if the JWT is valid."""
    token = _login_token(auth_coverage_client)
    response = auth_coverage_client.get(path, params={"token": token})
    assert response.status_code == 401


@pytest.mark.parametrize("path", SSE_PATHS)
def test_sse_endpoints_accept_bearer_token(auth_coverage_client, path):
    """With a Bearer JWT the router-level dependency lets it through.

    The status after that is decided by the endpoint itself (session missing, endpoint retired, or the project
    events service not set up without the lifespan); here we only assert the auth layer did not refuse.
    """
    token = _login_token(auth_coverage_client)
    response = auth_coverage_client.get(path, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code != 401


@pytest.mark.parametrize("path", SSE_PATHS)
def test_sse_endpoints_accept_api_key(auth_coverage_client, path):
    """With an ``arc-`` API Key the router-level dependency lets it through."""
    key = "arc-auth-coverage-key"
    key_hash = auth_module.hash_api_key(key)
    auth_module._set_api_key_cache(key_hash, {"sub": "apikey:coverage", "via": "apikey"})
    try:
        response = auth_coverage_client.get(path, headers={"Authorization": f"Bearer {key}"})
        assert response.status_code != 401
    finally:
        auth_module.invalidate_api_key_cache(key_hash)


@pytest.mark.parametrize("path", SSE_PATHS)
def test_sse_endpoints_allow_anonymous_when_auth_disabled(auth_coverage_client, path):
    """With AUTH_ENABLED=false, SSE behaves like other protected endpoints and anonymous requests are let through
    too.
    """
    with patch.dict(os.environ, {"AUTH_ENABLED": "false"}):
        assert auth_coverage_client.get(path).status_code != 401


def test_trial_artifact_rejects_query_token(auth_coverage_client):
    """Trial artifacts should not put reusable session credentials in the URL."""
    token = auth_coverage_client.post(
        "/api/v1/auth/token",
        data={"username": "testuser", "password": "testpass"},
    ).json()["access_token"]
    response = auth_coverage_client.get(
        "/api/v1/custom-endpoints/trial-runs/missing/artifact",
        params={"token": token},
    )
    assert response.status_code == 401


def test_trial_artifact_accepts_bearer_token(auth_coverage_client):
    token = auth_coverage_client.post(
        "/api/v1/auth/token",
        data={"username": "testuser", "password": "testpass"},
    ).json()["access_token"]
    response = auth_coverage_client.get(
        "/api/v1/custom-endpoints/trial-runs/missing/artifact",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/projects/demo/export?download_token=not-a-valid-token",
        "/api/v1/projects/demo/edit-timelines/tl-00000000/jianying-draft/download"
        "?download_token=not-a-valid-token&draft_path=/tmp/d",
    ],
)
def test_export_endpoints_reject_forged_token(auth_coverage_client, path):
    """Export uses a short-lived download token; a forged one must be refused by verify_download_token."""
    assert auth_coverage_client.get(path).status_code in (401, 403)


def test_authenticated_request_passes(auth_coverage_client):
    """With a valid token the router-level dependency lets it through."""
    token = auth_coverage_client.post(
        "/api/v1/auth/token",
        data={"username": "testuser", "password": "testpass"},
    ).json()["access_token"]
    assert auth_coverage_client.get(_PROBE_ENDPOINT, headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_auth_disabled_bypasses_enforcement(auth_coverage_client):
    """With AUTH_ENABLED=false nothing is intercepted, keeping local no-auth deployments usable."""
    with patch.dict(os.environ, {"AUTH_ENABLED": "false"}):
        assert auth_coverage_client.get(_PROBE_ENDPOINT).status_code == 200


def test_download_token_rejected_as_bearer(auth_coverage_client):
    """A download token with a purpose claim is not a session credential: a protected endpoint gives 401 when it is
    carried as Bearer.
    """
    token = auth_module.create_download_token("testuser", "demo")
    response = auth_coverage_client.get(_PROBE_ENDPOINT, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_export_endpoint_accepts_download_token(auth_coverage_client):
    """The download endpoint's own check still accepts the same token: the auth layer lets it through, and the
    status after that is decided by the endpoint itself.
    """
    token = auth_module.create_download_token("testuser", "demo")
    response = auth_coverage_client.get("/api/v1/projects/demo/export", params={"download_token": token})
    assert response.status_code not in (401, 403)
