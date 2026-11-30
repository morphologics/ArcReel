"""Parsing rules for ``CORS_ORIGINS``; the app middleware and the remote MCP mount share this one result."""

from __future__ import annotations

import os
from unittest.mock import patch

from server.cors_config import resolve_cors_policy


class TestCorsOriginsParsing:
    def test_unset_defaults_to_wildcard_no_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            assert resolve_cors_policy() == (["*"], False)

    def test_explicit_wildcard_keeps_credentials_off(self):
        assert resolve_cors_policy("*") == (["*"], False)

    def test_empty_string_falls_back_to_wildcard(self):
        assert resolve_cors_policy("   ") == (["*"], False)

    def test_single_origin_enables_credentials(self):
        assert resolve_cors_policy("http://localhost:5173") == (["http://localhost:5173"], True)

    def test_multiple_origins_parsed_and_stripped(self):
        origins, credentials = resolve_cors_policy(" http://a.example.com , http://b.example.com,http://c.example.com ")
        assert origins == ["http://a.example.com", "http://b.example.com", "http://c.example.com"]
        assert credentials is True

    def test_empty_segments_dropped(self):
        assert resolve_cors_policy("http://a,,http://b,") == (["http://a", "http://b"], True)

    def test_mixed_wildcard_with_specific_origin_collapses_to_wildcard(self):
        """When `*` appears in the allowlist, the whole thing degrades to wildcard + credentials=False,
        avoiding Starlette's `RuntimeError` (the CORS spec forbids wildcard together with credentials).
        """
        assert resolve_cors_policy("http://localhost:5173, *") == (["*"], False)
