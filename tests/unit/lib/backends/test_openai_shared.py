"""Behavior of the create_openai_client client factory."""

from lib.backends.openai_shared import create_openai_client
from lib.config.url_utils import OFFICIAL_OPENAI_BASE_URL


class TestCreateOpenAIClientBaseURL:
    """The only source of base_url is the DB config: an empty value pins the official endpoint; env vars must not silently override routing."""

    def test_empty_base_url_ignores_env_var(self, monkeypatch):
        # AsyncOpenAI falls back to reading OPENAI_BASE_URL on an empty base_url; the factory must pin the official value explicitly.
        monkeypatch.setenv("OPENAI_BASE_URL", "https://relay.example.com/v1")
        client = create_openai_client(api_key="x", base_url=None)
        assert str(client.base_url).rstrip("/") == OFFICIAL_OPENAI_BASE_URL.rstrip("/")

    def test_whitespace_base_url_ignores_env_var(self, monkeypatch):
        monkeypatch.setenv("OPENAI_BASE_URL", "https://relay.example.com/v1")
        client = create_openai_client(api_key="x", base_url="   ")
        assert str(client.base_url).rstrip("/") == OFFICIAL_OPENAI_BASE_URL.rstrip("/")

    def test_explicit_base_url_preserved(self, monkeypatch):
        monkeypatch.setenv("OPENAI_BASE_URL", "https://relay.example.com/v1")
        client = create_openai_client(api_key="x", base_url="https://vllm.internal:8000/v1")
        assert str(client.base_url).rstrip("/") == "https://vllm.internal:8000/v1"
