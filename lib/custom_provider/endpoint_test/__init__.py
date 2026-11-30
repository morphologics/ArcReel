"""Three endpoint test modes: preview request, check response, test connection.

All three answer three progressively deeper questions about the same definition -- "what am I about to send", "what
do I read when the provider replies like this", "does a real send actually work". The first two send not a single
byte out; the third really submits and is billed.

The service layer matches the HTTP shape 1:1, has no session state, and responses contain no credentials: the router
is a thin wrapper, and external Agents use the same HTTP interface, so the two sides cannot grow separate semantics.
Judging the definition is always delegated to the shared validator of ``endpoint_definition``, execution always to
the runtime of ``declarative_backend`` -- this package adds no second set of rules.
"""

from .check import STAGES, FieldExtraction, PathAttempt, StageReport, check_response, parse_response_body
from .comfyui import ComfyuiConversions, comfyui_target, preview_comfyui_request
from .errors import EndpointTestDefinitionError
from .inputs import (
    ASSET_SOURCES,
    EndpointTestAssets,
    EndpointTestCredentials,
    EndpointTestParameters,
)
from .kinds import (
    SUPPORTED_KINDS,
    KindTestSupport,
    support_for_kind,
)
from .modes import TESTABLE_KINDS, EndpointTestMode, supports_test_mode
from .preview import PreviewedRequest, RequestPreview, preview_request
from .trial_run import (
    MAX_POLL_RESPONSES,
    TRIAL_RUN_STAGES,
    TRIAL_RUN_TTL_SECONDS,
    TrialRun,
    TrialRunBusyError,
    TrialRunManager,
    TrialRunStatus,
    TrialRunTarget,
    artifact_media_type,
    declarative_target,
    provider_from_base_url,
    shutdown_trial_runs,
    stage_report_payload,
    trial_run_manager,
)

__all__ = [
    "ASSET_SOURCES",
    "MAX_POLL_RESPONSES",
    "STAGES",
    "SUPPORTED_KINDS",
    "TESTABLE_KINDS",
    "TRIAL_RUN_STAGES",
    "TRIAL_RUN_TTL_SECONDS",
    "ComfyuiConversions",
    "EndpointTestAssets",
    "EndpointTestCredentials",
    "EndpointTestDefinitionError",
    "EndpointTestMode",
    "EndpointTestParameters",
    "FieldExtraction",
    "KindTestSupport",
    "PathAttempt",
    "PreviewedRequest",
    "RequestPreview",
    "StageReport",
    "TrialRun",
    "TrialRunBusyError",
    "TrialRunManager",
    "TrialRunStatus",
    "TrialRunTarget",
    "artifact_media_type",
    "check_response",
    "comfyui_target",
    "declarative_target",
    "parse_response_body",
    "preview_comfyui_request",
    "preview_request",
    "provider_from_base_url",
    "shutdown_trial_runs",
    "stage_report_payload",
    "support_for_kind",
    "supports_test_mode",
    "trial_run_manager",
]
