"""Custom provider module."""

import re

from lib.backends.providers import CUSTOM_PROVIDER_PREFIX as CUSTOM_PROVIDER_PREFIX
from lib.backends.providers import is_custom_provider as is_custom_provider
from lib.backends.providers import parse_provider_id as parse_provider_id

#: Key prefix of user-defined call endpoints (``ce-<id>``). Built-in endpoint keys must not use this prefix (``lib.custom_provider.
#: endpoints`` checks it at import time): both key sets share the model row's ``endpoint`` column and the endpoint lookup entry; the
#: prefix splits them into two never-overlapping namespaces, and it alone decides which side a lookup goes to.
CUSTOM_ENDPOINT_KEY_PREFIX = "ce-"


def make_provider_id(db_id: int) -> str:
    """Build a custom provider's provider_id string, e.g. 'custom-3'."""
    return f"{CUSTOM_PROVIDER_PREFIX}{db_id}"


def make_endpoint_key(db_id: int) -> str:
    """Build the endpoint key of a custom call endpoint, e.g. 'ce-3'. Keys are assigned by the system; shared files carry no key."""
    return f"{CUSTOM_ENDPOINT_KEY_PREFIX}{db_id}"


_CUSTOM_ENDPOINT_KEY = re.compile(rf"^{re.escape(CUSTOM_ENDPOINT_KEY_PREFIX)}([1-9][0-9]*)\Z")


def parse_endpoint_key(endpoint: str) -> int:
    """Extract the database ID from an endpoint key of the form 'ce-3'.

    Only the canonical form is accepted: prefix + a positive integer without leading zeros. The key's literal is its only
    canonical form; the delete path compares the model row's endpoint column by literal, so a looser parser would split the
    two paths' judgement of "the same endpoint".

    Raises:
        ValueError: non-canonical form (leading zeros, sign, whitespace, underscore separators, non-ASCII digits, etc.)



    Raises:
    """
    match = _CUSTOM_ENDPOINT_KEY.match(endpoint)
    if match is None:
        raise ValueError(f"malformed custom endpoint key: {endpoint!r}")
    return int(match.group(1))


def is_custom_endpoint(endpoint: str) -> bool:
    """Whether this is a custom call endpoint key."""
    return endpoint.startswith(CUSTOM_ENDPOINT_KEY_PREFIX)
