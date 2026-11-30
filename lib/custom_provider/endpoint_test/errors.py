"""Failure signals of endpoint testing.

An invalid definition and render-time errors are the same thing at the interface -- "this definition cannot run
now" -- so both share :class:`DefinitionDiagnostics`: diagnostics from the validator are carried out unchanged,
render-time errors are wrapped as one diagnostic of the same shape. Consumers (UI highlighting, Agent locating, test
assertions) therefore only need to know one ``{path, code, message}``.
"""

from __future__ import annotations

from arcreel_market_core.endpoint_definition import (
    DefinitionDiagnostics,
    DefinitionErrorCode,
    DefinitionIssue,
    JsonPathEvaluationError,
    TemplateRenderError,
)


class EndpointTestDefinitionError(Exception):
    """This definition cannot run the requested test; carries diagnostics isomorphic to the save endpoint's."""

    def __init__(self, diagnostics: DefinitionDiagnostics) -> None:
        self.diagnostics = diagnostics
        super().__init__("endpoint definition cannot be executed")

    @classmethod
    def from_render_failure(
        cls, path: str, detail: str | TemplateRenderError | JsonPathEvaluationError
    ) -> EndpointTestDefinitionError:
        """Wrap a template rendering or JSONPath evaluation failure as a single structured diagnostic."""
        if isinstance(detail, TemplateRenderError | JsonPathEvaluationError):
            issue = DefinitionIssue(path=path, code=detail.code, params=detail.message.params)
        else:
            issue = DefinitionIssue(
                path=path,
                code=DefinitionErrorCode.TEMPLATE_RENDER_FAILED,
                params={"detail": detail},
            )
        return cls(DefinitionDiagnostics(errors=(issue,)))
