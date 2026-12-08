export type Access = { project_id: string; owner_token: string };
export type Status = "confirmed" | "unclear" | "missing";
export type Requirement = {
  id: string; text: string; status: Status; version: number;
  resolved_gap?: boolean;
  decision_coverage?: { review_pending?: boolean };
  evidence: { quote: string; source_id: string | null; answer_id: string | null; start: number; end: number }[];
};
export type Question = {
  id: string; prompt: string; phase: string; state: string; owner: string;
  answer: string | null;
  form: { kind: string; options: string[]; allow_other: boolean; help_text: string | null; visual_key: string | null };
};
export type Brief = {
  id: string; version: number; content_markdown: string; incomplete: boolean; origin: string; review_status: string;
  validation_status?: "generated_draft" | "unvalidated_draft" | "validated" | "stale";
};
export type Workflow = { project_version: number; next_action: string; unresolved_count: number; notes: string[]; client_details_ready_to_ask?: boolean; scope_refinement_available?: boolean };
export type Simulation = {
  stale: boolean; result: {
    model_used: boolean; modules: { name: string; triggering_requirement_id: string }[];
    graph_version?: number | null;
    engine_version?: number;
    findings: {
      decision_id: string; question: string; severity: string; rationale: string; owner: string;
      scenario: string; triggering_requirement_id: string; blocked_by?: string[];
      implementation_task?: string | null; scenario_detail?: string | null;
      critical?: boolean; priority?: number | null;
    }[];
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
  constructor(readonly status: number, message: string) { super(message); }
}
const apiBase = import.meta.env.VITE_API_BASE_URL?.trim().replace(/\/+$/, "") ?? "";

export async function request<T>(
  path: string, { method = "GET", body, headers = {}, file = false }: {
    method?: string; body?: object; headers?: Record<string, string>; file?: boolean;
  } = {},
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(apiBase + path, {
      method, cache: "no-store",
      headers: { ...(body ? { "Content-Type": "application/json" } : {}), ...headers },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error("Could not connect to BriefReady. Check that the API is running and try again.");
  }
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    const detail = payload?.detail;
    const message = typeof detail === "string" ? detail :
      Array.isArray(detail) ? detail.map((entry: { msg?: string }) => entry.msg).filter(Boolean).join(". ") :
      `Request failed (${response.status}). Try again.`;
    throw new ApiError(response.status, message);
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
}
export function projectApi(access: Access) {
  const base = `/api/projects/${encodeURIComponent(access.project_id)}`;
  return <T,>(path: string, options: Parameters<typeof request>[1] = {}) => request<T>(base + path, {
    ...options, headers: { Authorization: `Bearer ${access.owner_token}`, ...options.headers },
  });
}
export function optional<T>(promise: Promise<T>): Promise<T | null> {
  return promise.catch((error: unknown) => {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  });
}
