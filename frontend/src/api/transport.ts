
import { getToken, clearToken } from "@/utils/auth";
import type { SseStreamError } from "@/utils/sse-stream";
import { isDemoProject } from "@/onboarding/demo-project";
import i18n from "@/i18n";
import {
  AgentFailureError,
  ApiRequestError,
  ReadOnlyModeError,
  ReferenceProjectionError,
  ScriptEditCommandError,
  SpeechAdmissionError,
  isAgentFailureDetail,
  isReferenceProjectionAdmission,
  isScriptEditResult,
  isSpeechAdmission,
  messageFromDetail,
  locateDiagnosticItems,
  type ErrorResponse,
} from "./errors";

export const API_BASE = "/api/v1";

function requestErrorMessage(error: ErrorResponse, fallback: string): string {
  return error.code === "asset_resource_busy"
    ? i18n.t("errors:asset_resource_busy")
    : messageFromDetail(error.detail, fallback);
}

export async function throwIfNotOk(response: Response, fallbackMsg: string): Promise<void> {
  if (!response.ok) {
    // YouReel: custom fetches only hand over the answer: the method isn't known here, the path is the answer's
    noteFailedResponse(null, response.url ? new URL(response.url, globalThis.location.href).pathname : "", response);
    handleUnauthorized(response);
    const error = await response
      .json()
      .catch(() => ({ detail: response.statusText })) as ErrorResponse;
    const detail = error.detail;
    if (isReferenceProjectionAdmission(detail)) {
      throw new ReferenceProjectionError(detail);
    }
    if (isSpeechAdmission(detail)) {
      throw new SpeechAdmissionError(detail);
    }
    throw new ApiRequestError(requestErrorMessage(error, fallbackMsg), error.diagnostic, response.status);
  }
}

/** YouReel: a request that failed by the network (`status` null) or with HTTP 5xx. */
export interface RequestFailure {
  /** null for custom fetches checked by {@link throwIfNotOk}: only the answer is handed over there */
  method: string | null;
  /** The request's path (with the API prefix); may carry a query string (the reporter strips it, the backend again) */
  path: string;
  status: number | null;
  message: string;
}

let requestFailureObserver: ((failure: RequestFailure) => void) | null = null;

/**
 * YouReel: who is told about failed requests (src/diagnostics/client-error-reporter.ts records them for Settings →
 * Options → Diagnostics); null stops it. Only network errors and 5xx: 4xx answers are the backend's own refusals and
 * already surface as error toasts, which the reporter records on their own. Aborted requests aren't
 * failures.
 */
export function setRequestFailureObserver(observer: ((failure: RequestFailure) => void) | null): void {
  requestFailureObserver = observer;
}

function noteRequestFailure(failure: RequestFailure): void {
  try {
    requestFailureObserver?.(failure);
  } catch {
    // the observer must never change what the caller gets
  }
}

function noteFailedResponse(method: string | null, path: string, response: Response): void {
  if (response.status < 500) return;
  noteRequestFailure({
    method,
    path,
    status: response.status,
    message: `HTTP ${response.status}${response.statusText ? ` ${response.statusText}` : ""}`,
  });
}

function noteNetworkError(method: string, path: string, error: unknown, signal?: AbortSignal | null): void {
  if (signal?.aborted || (error instanceof DOMException && error.name === "AbortError")) return;
  noteRequestFailure({
    method,
    path,
    status: null,
    message: error instanceof Error ? error.message : String(error),
  });
}

export function handleUnauthorized(response: Response): void {
  if (response.status !== 401) return;
  redirectToLogin();
  throw new Error(i18n.t("errors:session_expired"));
}

function redirectToLogin(): void {
  clearToken();
  const current = `${globalThis.location.pathname}${globalThis.location.search}${globalThis.location.hash}`;
  globalThis.location.href = current.startsWith("/app/")
    ? `/login?from=${encodeURIComponent(current)}`
    : "/login";
}

let apiReadOnly = false;

export function setApiReadOnly(readOnly: boolean): void {
  apiReadOnly = readOnly;
}

const RESERVED_PROJECT_ENDPOINTS = new Set(["/projects/import"]);

// YouReel: client error reports (src/diagnostics/client-error-reporter.ts) write only the error log, no project data;
// errors hit during the demo tour are worth keeping too
const READ_ONLY_GATE_EXEMPT_ENDPOINTS = new Set(["/onboarding/seen", "/diagnostics/client-errors"]);

function extractProjectName(endpoint: string): string | null {
  if (RESERVED_PROJECT_ENDPOINTS.has(endpoint)) return null;
  const match = /^\/projects\/([^/?]+)/.exec(endpoint);
  if (!match) return null;
  return decodeURIComponent(match[1]);
}

function isReadOnlyGateBlocking(endpoint: string): boolean {
  if (!apiReadOnly) return false;
  if (READ_ONLY_GATE_EXEMPT_ENDPOINTS.has(endpoint)) return false;
  const projectName = extractProjectName(endpoint);
  return projectName === null || isDemoProject(projectName);
}

export function withAuth(endpoint: string, options: RequestInit = {}): RequestInit {
  const method = (options.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD" && isReadOnlyGateBlocking(endpoint)) {
    throw new ReadOnlyModeError(method);
  }
  const token = getToken();
  const headers = new Headers(options.headers);
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  headers.set("Accept-Language", i18n.language || "zh");
  return { ...options, headers };
}

export function sseHeaders(): HeadersInit {
  const headers: Record<string, string> = { "Accept-Language": i18n.language || "zh" };
  const token = getToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

export function parseSseJson(data: string, label: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(data || "{}");
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch (err) {
    console.error(`Failed to parse ${label} SSE data:`, err, data);
    return null;
  }
}

export function sseErrorHandler(onError?: (error: SseStreamError) => void) {
  return (error: SseStreamError) => {
    if (error.status === 401) {
      redirectToLogin();
    }
    onError?.(error);
  };
}

export async function requestJson<T = unknown>(
  endpoint: string,
  options: RequestInit = {},
  onHeaders?: (headers: Headers) => void,
): Promise<T> {
  const url = `${API_BASE}${endpoint}`;
  const defaultOptions: RequestInit = {
    headers: {
      "Content-Type": "application/json",
    },
  };

  const init = withAuth(endpoint, { ...defaultOptions, ...options });
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    // YouReel: a network error (or an abort, which isn't reported) — told to the failure observer, then thrown as before
    noteNetworkError((init.method ?? "GET").toUpperCase(), url, error, options.signal);
    throw error;
  }

  if (!response.ok) {
    noteFailedResponse((init.method ?? "GET").toUpperCase(), url, response);
    handleUnauthorized(response);
    const payload = await response
      .json()
      .catch(() => ({ detail: response.statusText })) as unknown;
    const error = payload as ErrorResponse;
    const detail = isScriptEditResult(payload) ? payload : error.detail;
    if (isScriptEditResult(detail) || isSpeechAdmission(detail)) {
      await locateDiagnosticItems(extractProjectName(endpoint), detail, options.signal ?? undefined);
      throw isScriptEditResult(detail) ? new ScriptEditCommandError(detail) : new SpeechAdmissionError(detail);
    }
    if (isAgentFailureDetail(error.detail)) {
      throw new AgentFailureError(error.detail.message, error.detail.failure);
    }
    if (isReferenceProjectionAdmission(error.detail)) {
      throw new ReferenceProjectionError(error.detail);
    }
    throw new ApiRequestError(
      requestErrorMessage(error, i18n.t("errors:request_failed")),
      error.diagnostic,
      response.status,
      error.detail,
    );
  }

  onHeaders?.(response.headers);
  if (response.status === 204) {
    return undefined as T;
  }
  return response.json() as Promise<T>;
}
