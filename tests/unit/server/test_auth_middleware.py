"""
Authentication dependency injection integration tests

Tests that authentication behaves correctly on each path after replacing the middleware.
"""

import os
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import server.auth as auth_module


@pytest.fixture(autouse=True)
def auth_env():
    """Set fixed authentication env vars for all tests and clear the cache afterwards."""
    auth_module._cached_token_secret = None
    auth_module._cached_password_hash = None
    with patch.dict(
        os.environ,
        {
            "AUTH_USERNAME": "testuser",
            "AUTH_PASSWORD": "testpass",
            "AUTH_TOKEN_SECRET": "test-middleware-secret-key-at-least-32-bytes",
        },
    ):
        yield
    auth_module._cached_token_secret = None
    auth_module._cached_password_hash = None


@pytest.fixture
def middleware_client(app_lifespan_stubs):
    """Create a test client using the real app."""
    from server.app import app

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _login(middleware_client: TestClient) -> str:
    """Helper: log in and return the access_token."""
    resp = middleware_client.post(
        "/api/v1/auth/token",
        data={"username": "testuser", "password": "testpass"},
    )
    assert resp.status_code == 200
    return resp.json()["access_token"]


class TestAuthIntegration:
    def test_health_no_auth(self, middleware_client):
        """GET /health needs no authentication and returns 200"""
        resp = middleware_client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_login_no_auth(self, middleware_client):
        """POST /api/v1/auth/token needs no authentication"""
        resp = middleware_client.post(
            "/api/v1/auth/token",
            data={"username": "testuser", "password": "testpass"},
        )
        assert resp.status_code == 200
        assert "access_token" in resp.json()

    def test_api_without_token(self, middleware_client):
        """GET /api/v1/projects without a token returns 401"""
        resp = middleware_client.get("/api/v1/projects")
        assert resp.status_code == 401

    def test_api_with_valid_token(self, middleware_client):
        """Log in first to get a token, then access the API with it; should not return 401"""
        token = _login(middleware_client)
        resp = middleware_client.get(
            "/api/v1/projects",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code != 401

    def test_api_with_invalid_token(self, middleware_client):
        """Access with an invalid token returns 401"""
        resp = middleware_client.get(
            "/api/v1/projects",
            headers={"Authorization": "Bearer invalid-token-value"},
        )
        assert resp.status_code == 401

    def test_docs_page_accessible(self, middleware_client):
        """The /docs Swagger UI should be accessible"""
        resp = middleware_client.get("/docs")
        assert resp.status_code == 200

    def test_frontend_path_no_auth(self, middleware_client):
        """Frontend paths (not starting with /api/) need no authentication"""
        resp = middleware_client.get("/app/projects")
        assert resp.status_code != 401
