import type { Access } from "./api";
import { projectApi } from "./api";

export const changeKinds = {
  add: "Add requirement",
  modify: "Modify requirement",
  remove: "Remove requirement",
  exclude: "Exclude from scope",
  correct_evidence: "Correct evidence",
  change_policy: "Change policy",
  introduce_capability: "Introduce capability",
  change_scope: "Change scope",
};

export type ChangeKind = keyof typeof changeKinds;
export type ChangeEdit = {
  kind: ChangeKind;
  requirement_id: string | null;
  expected_requirement_version: number | null;
  text: string | null;
};
type BoundChange = {
  edit: ChangeEdit;
  result_requirement_id: string;
  prior: { text: string; version: number } | null;
};
type RequirementImpact = { requirement_id: string; text: string };
export type ImpactPreview = {
  status: "ready" | "needs_mapping";
  base_revision: number;
  proposal_version: number;
  preview_token: string | null;
  direct_changes: BoundChange[];
  analysis?: {
    status: "interpreted" | "needs_clarification" | "unavailable";
    summary: string;
    clarification: string;
    questions: string[];
  } | null;
  introduced_capabilities: string[];
  removed_capabilities: string[];
  affected_workflows: string[];
  introduced_workflows: string[];
  removed_workflows: string[];
  affected_requirements: RequirementImpact[];
  unaffected_requirement_ids: string[];
  unmapped_change_indexes: number[];
  reconsider_decisions: string[];
  dependency_impacts: { key: string; path: string[] }[];
  new_findings: { decision_id: string; question: string; critical: boolean }[];
  mapping_suggestions: RequirementImpact[];
  suggested_workflows: string[];
  symbolic_coverage: string;
  compiler_status: string | null;
  grounded_rule_count?: number;
  scenarios_rerun: number;
  reused_workflows: number;
  consistency: { status: "sat" | "unsat" | "unknown" } | null;
};
export type AppliedProposal = {
  proposal_id: string;
  applied_revision: number;
  proposal_version: number;
  requirement_ids: string[];
  question_ids: string[];
};
export type ChangeProposal = {
  id: string;
  project_version: number;
  base_revision: number;
  version: number;
  raw_request: string;
  state: "draft" | "discarded" | "applied";
  changes: BoundChange[];
  preview: ImpactPreview | null;
  application: AppliedProposal | null;
};

const base = "/change-proposals";
export const proposalPageSize = 20;

export const requiresTarget = (kind: ChangeKind) => kind !== "add" && kind !== "introduce_capability";

export function livingBriefApi(access: Access) {
  const api = projectApi(access);
  const path = (id: string) => `${base}/${encodeURIComponent(id)}`;
  const revisions = (proposal: ChangeProposal, projectVersion: number) => ({
    expected_project_version: projectVersion, expected_proposal_version: proposal.version,
  });
  return {
    list: (offset: number, signal?: AbortSignal) => api<ChangeProposal[]>(
      `${base}?limit=${proposalPageSize}&offset=${offset}`, { signal }),
    read: (id: string) => api<ChangeProposal>(path(id)),
    create: (raw: string, projectVersion: number, key: string) => api<ChangeProposal>(base, {
      method: "POST", headers: { "Idempotency-Key": key },
      body: { raw_request: raw, expected_project_version: projectVersion },
    }),
    save: (proposal: ChangeProposal, projectVersion: number, changes: ChangeEdit[]) => api<ChangeProposal>(path(proposal.id), {
      method: "PATCH", body: { ...revisions(proposal, projectVersion), changes },
    }),
    preview: (proposal: ChangeProposal, projectVersion: number, interpretation?: { clarification: string }) => api<ImpactPreview>(`${path(proposal.id)}/preview`, {
      method: "POST", body: { ...revisions(proposal, projectVersion),
        ...(interpretation ? { interpret: true, clarification: interpretation.clarification } : {}) },
    }),
    apply: (proposal: ChangeProposal, preview: ImpactPreview) => api<AppliedProposal>(`${path(proposal.id)}/apply`, {
      method: "POST", body: { ...revisions(proposal, preview.base_revision), confirm_apply: true, preview_token: preview.preview_token },
    }),
    discard: (proposal: ChangeProposal) => api<ChangeProposal>(`${path(proposal.id)}/discard`, {
      method: "POST", body: { expected_proposal_version: proposal.version },
    }),
  };
}
