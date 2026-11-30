""""Fetch models" for built-in providers: call the provider's model list endpoint, take only the model IDs, and match exactly against the API model names in the list (docs/adr/0105).

7 built-in providers have a usable list endpoint: gemini-aistudio and gemini-vertex use the google shape; openai, grok,
dashscope, minimax and agnes use the OpenAI-compatible shape. Other metadata returned by the list endpoint is not read;
the result is also not used to judge whether a model is usable, since that varies by account and region.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from arcreel_catalog_core import CatalogEntry
from lib.catalog import query as catalog
from lib.catalog.model_id import has_dot_segment
from lib.custom_provider.endpoints import infer_media_type

DiscoveryForm = Literal["google", "openai"]

BUILTIN_DISCOVERY_FORMS: Mapping[str, DiscoveryForm] = {
    "gemini-aistudio": "google",
    "gemini-vertex": "google",
    "openai": "openai",
    "grok": "openai",
    "dashscope": "openai",
    "minimax": "openai",
    "agnes": "openai",
}

#: xAI's OpenAI-compatible endpoint address; grok's backend uses xai_sdk and doesn't store an address in the config.
XAI_OPENAI_BASE_URL = "https://api.x.ai/v1"


class BuiltinDiscoveryConfigError(ValueError):
    """The credential lacks a field needed to fetch models (e.g. the Vertex credential file doesn't exist or has no project_id). ``code`` is the i18n key of the error message."""

    def __init__(self, code: str, **params: object) -> None:
        super().__init__(code)
        self.code = code
        self.params = params


@dataclass(frozen=True)
class DiscoveredBuiltinModel:
    """One fetched model.

    When ``recognized`` is true it matched an officially listed model in the list, and ``model_key`` is its model key
    (an amphibious model's API model name matches two model keys, one row each); when not matched ``model_key`` is
    ``None``, and ``media_type`` comes first from the entry matched by name, else inferred from the name, and is used as
    the user-added model's media type when added; ``entry`` is the entry matched by name (``None`` if none), which calls
    are priced by after adding.
    """

    model_id: str
    media_type: str
    recognized: bool
    model_key: str | None
    entry: CatalogEntry | None


def is_discoverable(provider_id: str) -> bool:
    return provider_id in BUILTIN_DISCOVERY_FORMS


def match_by_name(provider_id: str, model_id: str) -> tuple[str, CatalogEntry | None]:
    """When no officially listed model matches, the entry and media type matched by name (docs/adr/0105).

    When the name directly maps to an entry, the entry's media type is used; an amphibious model's name doesn't map to a
    single entry, so the media type is first inferred from the name, then looked up once within that media type. This is
    consistent with how a user-added model maps to an entry via ``catalog.find_entry`` after adding, so the entry matched
    here is exactly the one pricing will be based on after adding.
    """
    entry = catalog.find_entry(model_id)
    if entry is not None:
        return entry.media_type, entry
    media_type = infer_media_type(model_id, BUILTIN_DISCOVERY_FORMS.get(provider_id, "openai"))
    return media_type, catalog.find_entry(model_id, media_type=media_type)


def name_media_type(provider_id: str, model_id: str) -> str:
    """Media type when no officially listed model matches: the entry's if the name maps to one, otherwise inferred from the name (same rules as custom provider model discovery)."""
    return match_by_name(provider_id, model_id)[0]


def classify_model_ids(provider_id: str, model_ids: list[str]) -> list[DiscoveredBuiltinModel]:
    """Match exactly against the API model names in the list; results sorted by model ID and deduplicated."""
    official: dict[str, list[catalog.ProviderModelView]] = {}
    for view in catalog.provider_models(provider_id):
        if view.official:
            official.setdefault(view.api_model_name, []).append(view)
    result: list[DiscoveredBuiltinModel] = []
    # IDs containing dot segments are rejected when added (see model_id.py), so they are not put in the addable list
    for model_id in sorted({m for m in model_ids if not has_dot_segment(m)}):
        views = official.get(model_id)
        if views:
            result.extend(
                DiscoveredBuiltinModel(model_id, view.model.media_type, True, view.model_id, view.entry)
                for view in views
            )
        else:
            media_type, entry = match_by_name(provider_id, model_id)
            result.append(DiscoveredBuiltinModel(model_id, media_type, False, None, entry))
    return result


def list_model_ids(provider_id: str, config: Mapping[str, str]) -> list[str]:
    """Call the built-in provider's model list endpoint and return the model IDs; performs network requests synchronously, the caller runs it in a thread.

    ``config`` is the provider config with the credential overlaid (``api_key``, ``base_url``, ``credentials_path``).

    Raises:
        BuiltinDiscoveryConfigError: the credential lacks a field needed to fetch models.
        ValueError: ``provider_id`` has no model list endpoint.



    Raises:
    """
    match provider_id:
        case "gemini-aistudio":
            return _list_google_aistudio(config)
        case "gemini-vertex":
            return _list_google_vertex(config)
        case "openai" | "grok" | "dashscope" | "minimax" | "agnes":
            return _list_openai(config["api_key"], _openai_base_url(provider_id, config.get("base_url")))
        case _:
            raise ValueError(f"provider {provider_id!r} has no model list API")


def _openai_base_url(provider_id: str, configured: str | None) -> str:
    """Address of the list endpoint; an explicit address is returned for every provider. With ``None`` the OpenAI SDK reads the ``OPENAI_BASE_URL`` env var instead and would send the key there."""
    match provider_id:
        case "grok":
            return XAI_OPENAI_BASE_URL
        case "dashscope":
            from lib.backends.dashscope_shared import dashscope_text_base_url

            return dashscope_text_base_url(configured)
        case "minimax":
            from lib.backends.minimax_shared import minimax_text_base_url

            return minimax_text_base_url(configured)
        case "agnes":
            from lib.backends.agnes_shared import agnes_base_url

            return agnes_base_url(configured)
        case _:
            from lib.config.url_utils import OFFICIAL_OPENAI_BASE_URL

            return (configured or "").strip() or OFFICIAL_OPENAI_BASE_URL


#: Timeout of a single model list request. The caller has its own overall time limit; here the thread ends with it instead of hanging on the SDK's default long timeout and retries.
_LIST_TIMEOUT_SECONDS = 30
#: The same timeout in the unit of the genai SDK's ``HttpOptions.timeout`` (milliseconds); without ``retry_options`` it doesn't retry.
_GENAI_LIST_TIMEOUT_MS = _LIST_TIMEOUT_SECONDS * 1000


def _list_openai(api_key: str, base_url: str) -> list[str]:
    from openai import OpenAI

    with OpenAI(api_key=api_key, base_url=base_url, timeout=_LIST_TIMEOUT_SECONDS, max_retries=0) as client:
        return [m.id for m in client.models.list() if m.id]


def _short_name(name: str | None) -> str:
    """Strip path prefixes like ``models/``, ``publishers/google/models/``."""
    return (name or "").rsplit("/", 1)[-1]


def _list_google_aistudio(config: Mapping[str, str]) -> list[str]:
    from google import genai

    from lib.config.url_utils import ensure_google_base_url

    http_options: genai.types.HttpOptionsDict = {"timeout": _GENAI_LIST_TIMEOUT_MS}
    if base_url := config.get("base_url"):
        http_options["base_url"] = ensure_google_base_url(base_url)
    client = genai.Client(api_key=config["api_key"], http_options=http_options)
    return [name for m in client.models.list() if (name := _short_name(m.name))]


def _list_google_vertex(config: Mapping[str, str]) -> list[str]:
    from google import genai
    from google.oauth2 import service_account

    from lib.backends.gemini_shared import VERTEX_SCOPES

    credentials_path = config.get("credentials_path", "")
    if not credentials_path or not Path(credentials_path).is_file():
        raise BuiltinDiscoveryConfigError("file_not_found", path=credentials_path)
    with open(credentials_path, encoding="utf-8") as f:
        project_id = json.load(f).get("project_id")
    if not project_id:
        raise BuiltinDiscoveryConfigError("vertex_json_missing_project_id")
    credentials = service_account.Credentials.from_service_account_file(credentials_path, scopes=VERTEX_SCOPES)
    client = genai.Client(
        vertexai=True,
        project=project_id,
        location="global",
        credentials=credentials,
        http_options={"timeout": _GENAI_LIST_TIMEOUT_MS},
    )
    return [name for m in client.models.list() if (name := _short_name(m.name))]
