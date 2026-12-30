export type Access = { project_id: string; owner_token: string; guest?: true };
export type Account = { id: string; username: string; role: "admin" | "judge" };
export type LoginResult = { account: Account; access_token: string; expires_in: number };
export type TrialStatus = { state: "disabled" | "open" | "budget_exhausted" | "unavailable"; retention_hours: number | null };
export type Status = "confirmed" | "unclear" | "missing";
export type Requirement = {
  id: string; text: string; status: Status; version: number;
  resolved_gap?: boolean;
  decision_coverage?: { review_pending?: boolean; superseded?: boolean };
  evidence: { quote: string; source_id: string | null; answer_id: string | null; start: number; end: number }[];
};
export type Question = {
  id: string; prompt: string; phase: string; state: string; owner: string;
  answer: string | null;
  pending_answer?: {
    raw_text: string; key: string;
    voice?: { recognized_text: string; session_id: string };
    conversation_doubt?: { session_id: string; doubt_id: string };
  } | null;
  form: { kind: string; options: string[]; allow_other: boolean; help_text: string | null; visual_key: string | null };
  planning?: { workflow_doubt_id?: string; living_proposal_id?: string };
};
export type Brief = {
  id: string; version: number; content_markdown: string; incomplete: boolean; origin: string; review_status: string;
  validation_status?: "generated_draft" | "unvalidated_draft" | "validated" | "stale";
  verification_retry_available?: boolean;
  history_available?: boolean;
};
export type BriefVersion = Pick<Brief, "version" | "incomplete" | "origin" | "review_status"> & {
  created_at: string; source_project_version: number;
  audit_status: "validated" | "unverified" | "mismatch"; historical: boolean;
};
export type Recommendation = { decision_id: string; label: string; wording: string; rationale: string };
export type RecommendationChoice = { decision_id: string; action: "accept" | "edit" | "reject" | "defer"; wording?: string };
export type Workflow = { project_version: number; next_action: string; unresolved_count: number; notes: string[];
  client_details_ready_to_ask?: boolean; scope_refinement_available?: boolean;
  intelligence_upgrade?: boolean; recommendations?: Recommendation[] };
export type ReviewEvidence = Record<string, { requirement_version: number; quote: string; current: boolean }>;
export type FindingStatus = "resolved" | "question_open" | "deferred" | "blocked" | "unresolved";
export type ScenarioTrace = {
  scenario_id: string; outcome: string; fields: string[]; policy_evidence_ids: string[];
  steps: { state: string; event: string; actor: string; next_state: string | null }[];
};
type WorkflowReview = { traces: ScenarioTrace[]; stop_reasons: string[]; scope_evidence_ids: string[] };
export type Simulation = {
  id: string; project_version: number; stale: boolean;
  evidence?: ReviewEvidence;
  finding_dispositions?: Record<string, { status: FindingStatus; question_id: string | null }>;
  resolved_followups?: { decision_id: string; question_id: string; question: string }[];
  result: {
    modules: { name: string; triggering_requirement_id: string }[];
    findings: {
      decision_id: string; question: string; severity: string; rationale: string; owner: string;
      blocked_by?: string[]; deferred?: boolean; scenario_detail?: string | null; critical?: boolean;
      evidence_ids?: string[]; scenario_trace_id?: string | null;
    }[];
    discovery_status?: string;
    workflow_consistency?: { status: "sat" | "unsat" | "unknown"; evidence_ids: string[] } | null;
    workflow_scenarios?: {
      workflows: Record<string, WorkflowReview>; scenarios_evaluated: number; scenarios_rerun: number; reused_workflows: number;
      coverage: "complete" | "partial" | "no_workflows";
      cross_workflow?: { links: { link: { workflow_id: string; event: string; requires_workflow: string }; outcome: string }[] } | null;
      shared_resource?: { outcome: string; sharing_evidence_ids: string[]; capacity_evidence_ids: string[] } | null;
    } | null;
    novel_workflow_review?: { candidates: { trigger_evidence_id: string; scenario: string; question: string; evidence_ids: string[] }[] } | null;
  };
};
export type Quality = {
  stale: boolean; report: {
    document_audit_status: string; document_issues: string[]; semantic_review_status: string;
    finalization_allowed: boolean; summary: { assessed_pass_fraction: number | null; unresolved_count: number; unknown_count: number; blockers: string[] };
    audits: { requirement_id: string; criteria: { characteristic: string; outcome: string; reason: string }[] }[];
  };
};
export type Share = { id: string; brief_id: string; created_at: string; revoked_at: string | null };
export type CreatedShare = Share & { share_token: string; frontend_path: string };
export type SharedBrief = Pick<Brief, "content_markdown" | "incomplete" | "review_status"> & { brief_version: number };
export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly code?: string) { super(message); }
}
const apiBase = import.meta.env.VITE_API_BASE_URL?.trim().replace(/\/+$/, "") ?? "";
const transientStatuses = new Set([0, 408, 502, 503, 504]);
let accountToken: string | null = null;
let expiryTimer: number | undefined;

export function clearAccountSession() {
  accountToken = null;
  window.clearTimeout(expiryTimer);
}

function expireAccountSession(token: string) {
  if (accountToken !== token) return;
  clearAccountSession();
  window.dispatchEvent(new Event("briefready:session-ended"));
}

export function startAccountSession(result: LoginResult) {
  clearAccountSession();
  accountToken = result.access_token;
  expiryTimer = window.setTimeout(() => expireAccountSession(result.access_token), result.expires_in * 1000);
}

export function needsReconciliation(error: unknown) {
  return error instanceof ApiError && (error.status === 409 || transientStatuses.has(error.status));
}

export async function request<T>(
  path: string, { method = "GET", body, headers = {}, file = false, signal, guest = false }: {
    method?: string; body?: object; headers?: Record<string, string>; file?: boolean; signal?: AbortSignal; guest?: boolean;
  } = {},
): Promise<T> {
  const read = method === "GET" || method === "HEAD";
  const protectedRequest = !guest && !["/api/auth/login", "/api/auth/public-trial", "/api/health"].includes(path);
  const token = protectedRequest ? accountToken : null;
  const timeoutMs = read ? (file ? 45_000 : 10_000) : path.endsWith("/workflow/advance") ? 180_000 : 75_000;
  for (let attempt = 0; ; attempt++) {
    try {
      if (protectedRequest && (!token || token !== accountToken)) {
        throw new ApiError(401, "Sign in to continue.", "session_required");
      }
      return await fetchOnce<T>(path, method, body, headers, file, timeoutMs, token, signal);
    } catch (error) {
      if (!read || attempt >= 2 || signal?.aborted ||
          !(error instanceof ApiError && transientStatuses.has(error.status))) throw error;
      await new Promise(resolve => window.setTimeout(resolve, (350 + Math.random() * 200) * 2 ** attempt));
    }
  }
}

async function fetchOnce<T>(path: string, method: string, body: object | undefined,
  headers: Record<string, string>, file: boolean, timeoutMs: number, token: string | null, signal?: AbortSignal): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort(signal?.reason);
  signal?.throwIfAborted();
  signal?.addEventListener("abort", abort, { once: true });
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(apiBase + path, {
      method, cache: "no-store", credentials: "omit", signal: controller.signal,
      headers: { ...(body ? { "Content-Type": "application/json" } : {}), ...headers,
        ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      const detail = payload?.detail;
      const message = typeof detail?.message === "string" ? detail.message : typeof detail === "string" ? detail :
        Array.isArray(detail) ? detail.map((entry: { msg?: string }) => entry.msg).filter(Boolean).join(". ") :
        "We couldn't complete this request. Please try again.";
      if (token && response.status === 401 && detail?.code === "session_required") expireAccountSession(token);
      throw new ApiError(response.status, message, detail?.code);
    }
    if (response.status === 204) return undefined as T;
    if (file) {
      const disposition = response.headers.get("Content-Disposition") ?? "";
      const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
      let name = disposition.match(/filename="([^"]+)"/i)?.[1] ?? "";
      if (encodedName) {
        try { name = decodeURIComponent(encodedName); } catch { /* Use the plain filename. */ }
      }
      const blob = await response.blob();
      return new File([blob], name, { type: blob.type }) as T;
    }
    return await response.json() as T;
  } catch (error) {
    if (error instanceof ApiError || signal?.aborted) throw error;
    throw new ApiError(0, "Connection interrupted. Reconnect and check your progress before trying again.");
  } finally {
    window.clearTimeout(timeout);
    signal?.removeEventListener("abort", abort);
  }
}
export function projectApi(access: Access) {
  const base = `/api/projects/${encodeURIComponent(access.project_id)}`;
  return <T,>(path: string, options: Parameters<typeof request>[1] = {}) => request<T>(base + path, {
    ...options, guest: access.guest, headers: { "X-Project-Token": `Bearer ${access.owner_token}`, ...options.headers },
  });
}
export function optional<T>(promise: Promise<T>): Promise<T | null> {
  return promise.catch((error: unknown) => {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  });
}
