"""All message keys this package can produce.

This package carries no translation catalog; diagnostics carry only ``key + params``; the party that renders
them into natural language (the ArcReel app, clients of the official service) must prepare text in each
language for every key here. The set is derived from the code table and key table, so new codes or keys enter it automatically.
"""

from __future__ import annotations

from arcreel_market_core.comfyui.validator import REMOVED_FIELD_REASONS as COMFYUI_REMOVED_FIELD_REASONS
from arcreel_market_core.definition_diagnostics import DefinitionErrorCode
from arcreel_market_core.definition_diagnostics import message_key as definition_message_key
from arcreel_market_core.definition_schema_errors import SCHEMA_CONSTRAINT_KEYS
from arcreel_market_core.endpoint_definition.validator import REMOVED_FIELD_REASONS as DECLARATIVE_REMOVED_FIELD_REASONS
from arcreel_market_core.market.generate import META_NOT_OBJECT_KEY
from arcreel_market_core.market.issues import MarketIssueCode
from arcreel_market_core.market.issues import message_key as market_message_key
from arcreel_market_core.validation_messages import LITERAL_KEY

# All message keys used by endpoint definition diagnostics: diagnostic codes, notes on where a "field removed" went, and jsonschema constraint details.
DEFINITION_MESSAGE_KEYS: frozenset[str] = frozenset(
    {definition_message_key(code) for code in DefinitionErrorCode}
    | set(DECLARATIVE_REMOVED_FIELD_REASONS.values())
    | set(COMFYUI_REMOVED_FIELD_REASONS.values())
    | set(SCHEMA_CONSTRAINT_KEYS)
)

MARKET_MESSAGE_KEYS: frozenset[str] = frozenset(
    {market_message_key(code) for code in MarketIssueCode}
    | {
        META_NOT_OBJECT_KEY,
        "val_market_cli_check_failed",
        "val_market_cli_check_passed",
        "val_market_cli_generate_failed",
        "val_market_cli_generate_written",
    }
)

# All message keys this package can produce, including ``LITERAL_KEY`` which passes finished text through.
MESSAGE_KEYS: frozenset[str] = DEFINITION_MESSAGE_KEYS | MARKET_MESSAGE_KEYS | {LITERAL_KEY}
