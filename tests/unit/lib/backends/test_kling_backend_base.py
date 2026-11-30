"""Tests for the KlingBackendBase shared scaffolding base class: asserts the two Kling media backends' auth headers, credential
assembly and submit/poll skeleton have a single origin (defined only in the base class, not copied verbatim by subclasses).
"""

from __future__ import annotations

import inspect

import httpx
import jwt
import pytest

from lib.backends.image_backends.kling import KlingImageBackend
from lib.backends.kling_backend_base import KlingBackendBase
from lib.backends.video_backends.kling import KlingVideoBackend
from tests.http_capture import capture_http

_SECRET = "s" * 40


class TestSharedBaseLineage:
    def test_both_backends_subclass_shared_base(self):
        assert issubclass(KlingImageBackend, KlingBackendBase)
        assert issubclass(KlingVideoBackend, KlingBackendBase)


class TestSingleSourceScaffolding:
    def test_headers_defined_only_on_base(self):
        # _headers has a single origin: defined only in the base class, not overridden by subclasses (no verbatim copies).
        assert "_headers" in vars(KlingBackendBase)
        assert "_headers" not in vars(KlingImageBackend)
        assert "_headers" not in vars(KlingVideoBackend)

    def test_credential_dispatch_defined_only_on_base(self):
        # __init__'s credential dispatch + base_url normalization live in the base class; each subclass __init__ only does per-medium tail assembly.
        # _jwt / _static_api_key are instance attributes bound in __init__, not in the class __dict__ -- a vars() assertion would always pass and be useless,
        # so verify via source instead: subclass __init__ must delegate to super() and not re-copy the credential dispatch (any of these names means base logic was copied).
        for subclass in (KlingImageBackend, KlingVideoBackend):
            init_src = inspect.getsource(subclass.__init__)
            assert "super().__init__(" in init_src
            assert "_jwt" not in init_src
            assert "_static_api_key" not in init_src
        # name / model are base-class properties (class-level descriptors, really in the class __dict__); subclasses do not override them.
        assert "name" in vars(KlingBackendBase)
        assert "model" in vars(KlingBackendBase)
        assert "name" not in vars(KlingImageBackend)
        assert "name" not in vars(KlingVideoBackend)
        assert "model" not in vars(KlingImageBackend)
        assert "model" not in vars(KlingVideoBackend)

    def test_submit_and_poll_skeleton_on_base(self):
        assert "_submit_task" in vars(KlingBackendBase)
        assert "_poll_query" in vars(KlingBackendBase)
        assert "_poll_until_terminal" in vars(KlingBackendBase)


class TestDualModeAuthViaBase:
    def test_jwt_mode_signs_bearer_token(self):
        backend = KlingImageBackend(auth_mode="jwt", access_key="ak-1", secret_key=_SECRET)
        headers = backend._headers()
        token = headers["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, _SECRET, algorithms=["HS256"], options={"verify_exp": False})
        assert claims["iss"] == "ak-1"

    def test_bearer_mode_uses_static_key(self):
        backend = KlingVideoBackend(auth_mode="bearer", api_key="static-key")
        assert backend._headers()["Authorization"] == "Bearer static-key"

    def test_unknown_auth_mode_raises_from_base(self):
        with pytest.raises(ValueError, match=r"Unknown Kling auth_mode"):
            KlingImageBackend(auth_mode="oauth", api_key="k")


class TestPollErrorRedaction:
    async def test_poll_4xx_message_drops_query_credentials(self):
        # The exception message of a polling 4xx lands in task.error_message and logs via str(exc); credentials passed in the query
        # are rendered in the URL that raise_for_status writes into the message, so they must be redacted before raising.
        backend = KlingVideoBackend(auth_mode="bearer", api_key="static-key", base_url="https://kling.example/v1")
        with capture_http() as router:
            router.get(url__regex=r"^https://kling\.example/v1/tasks/job-1").mock(
                return_value=httpx.Response(403, json={"message": "forbidden"})
            )
            async with httpx.AsyncClient(params={"api_key": "SECRETKEY"}) as client:
                with pytest.raises(httpx.HTTPStatusError) as excinfo:
                    await backend._poll_query(client, "tasks/job-1")

        assert "SECRETKEY" not in str(excinfo.value)
        assert excinfo.value.response.status_code == 403
