import { useEffect, useRef, useState } from "react";
import { ApiError, projectApi } from "./api";
import type { Access, FindingStatus, ReviewEvidence, ScenarioTrace, Simulation } from "./api";
import { Badge, label, Notice } from "./components";

const findingLabels: Record<FindingStatus, string> = {
  resolved: "Resolved", question_open: "Question open", deferred: "Deferred", blocked: "Blocked", unresolved: "Unresolved",
};
const coverageLabels = { complete: "Complete", partial: "Partial", no_workflows: "No workflows" };

export function FreelancerReview({ access, projectVersion, activeQuestionId }: {
  access: Access; projectVersion: number; activeQuestionId?: string;
}) {
  const [open, setOpen] = useState(false);
  const [review, setReview] = useState<Simulation | null>();
  const [error, setError] = useState("");
  const [attempt, retry] = useState(0);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setReview(undefined); setError("");
    projectApi(access)<Simulation>("/simulation", { signal: controller.signal }).then(
      result => { if (!controller.signal.aborted) setReview(result); },
      cause => {
        if (controller.signal.aborted) return;
        if (cause instanceof ApiError && cause.status === 404) setReview(null);
        else setError(cause instanceof Error ? cause.message : "Could not load the review.");
      },
    );
    return () => controller.abort();
  }, [access, attempt, open, projectVersion]);

  return <details className="disclosure stack compact" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Freelancer review</summary>
    {open && <div className="stack compact">
      {review === undefined && !error && <p role="status">Loading Freelancer review…</p>}
      {review === null && <p>No review has been saved. It will appear here after Freelancer analysis runs.</p>}
      {error && <><Notice error message={error}/>
        <div className="actions"><button type="button" onClick={() => retry(value => value + 1)}>Retry review</button></div></>}
      {review && <SavedReview key={review.id} review={review} activeQuestionId={activeQuestionId}/>}
    </div>}
  </details>;
}

function SavedReview({ review, activeQuestionId }: { review: Simulation; activeQuestionId?: string }) {
  const [selection, setSelection] = useState<{ workflow: string; trace?: string }>();
  const heading = useRef<HTMLHeadingElement>(null);
  const result = review.result;
  const evidence = review.evidence ?? {};
  const symbolic = result.workflow_scenarios;
  const workflows = Object.entries(symbolic?.workflows ?? {});
  const selected = workflows.find(([id]) => id === selection?.workflow) ?? workflows[0];
  const traces = selected?.[1].traces ?? [];
  const trace = traces.find(item => item.scenario_id === selection?.trace) ?? traces[0];
  const knownFindings = new Set(result.findings.map(item => item.decision_id));
  const resolved = (review.resolved_followups ?? []).filter(item => !knownFindings.has(item.decision_id));

  return <div className="stack compact">
    <p className="muted small">Saved review of project revision {review.project_version}</p>
    {review.stale && <Notice message="The project changed since this review. Scenario results reflect the saved revision."/>}
    {result.discovery_status === "degraded" && <p>Some provider checks were unavailable during this review.</p>}
    {symbolic ? <>
      <dl className="review-metrics">
        <div><dt>Active workflows</dt><dd>{workflows.length}</dd></div>
        <div><dt>Scenarios evaluated</dt><dd>{symbolic.scenarios_evaluated}</dd></div>
        <div><dt>Scenarios rerun</dt><dd>{symbolic.scenarios_rerun}</dd></div>
        <div><dt>Workflows reused</dt><dd>{symbolic.reused_workflows}</dd></div>
        <div><dt>Coverage</dt><dd>{coverageLabels[symbolic.coverage]}</dd></div>
      </dl>
      {selected && <section className="stack compact divided" aria-labelledby="review-workflow-heading">
        <h3 id="review-workflow-heading" tabIndex={-1} ref={heading}>Workflow and scenario trace</h3>
        <label>Workflow<select value={selected[0]} onChange={event => setSelection({ workflow: event.target.value })}>
          {workflows.map(([id]) => <option key={id} value={id}>{label(id)}</option>)}
        </select></label>
        {selected[1].stop_reasons.length > 0 && <p>Run limits · {selected[1].stop_reasons.map(label).join(", ")}</p>}
        {trace ? <label>Scenario<select value={trace.scenario_id}
          onChange={event => setSelection({ workflow: selected[0], trace: event.target.value })}>
          {traces.map(item => <option key={item.scenario_id} value={item.scenario_id}>
            {label(item.scenario_id.split(/[.:]/).at(-1) ?? item.scenario_id)} · {label(item.outcome)}
          </option>)}
        </select></label> : <p>No trace was saved for this workflow.</p>}
        {trace && <TraceDiagram trace={trace}/>}
        <EvidenceList ids={trace?.policy_evidence_ids ?? []} evidence={evidence} title="Policy evidence"/>
        <EvidenceList ids={selected[1].scope_evidence_ids} evidence={evidence} title="Workflow scope evidence"/>
      </section>}
    </> : <p>No symbolic workflow results were saved for this review.</p>}
    {result.workflow_consistency && <section className="stack compact divided" aria-label="Rule consistency">
      <h3>Rule consistency</h3>
      <p>{({ sat: "No conflict found in the checked rules.", unsat: "The checked rules contain a conflict.",
             unknown: "The solver could not verify rule consistency." })[result.workflow_consistency.status]}</p>
      <EvidenceList ids={result.workflow_consistency.evidence_ids} evidence={evidence}/>
    </section>}
    {!!symbolic?.cross_workflow?.links.length && <details>
      <summary>Workflow prerequisites</summary>
      <ul>{symbolic.cross_workflow.links.map(({ link, outcome }) => <li key={`${link.workflow_id}:${link.event}:${link.requires_workflow}`}>
        {label(link.workflow_id)} requires {label(link.requires_workflow)} for {label(link.event)} · {label(outcome)}
      </li>)}</ul>
    </details>}
    {symbolic?.shared_resource && <details>
      <summary>Shared staffing · {label(symbolic.shared_resource.outcome)}</summary>
      <EvidenceList ids={[...symbolic.shared_resource.sharing_evidence_ids, ...symbolic.shared_resource.capacity_evidence_ids]} evidence={evidence}/>
    </details>}
    <section className="stack compact divided" aria-label="Freelancer findings">
      <h3>Findings</h3>
      {!result.findings.length && <p>No findings were saved for this review.</p>}
      {result.findings.map(finding => {
        const disposition = review.finding_dispositions?.[finding.decision_id];
        const status = disposition?.status ?? (finding.deferred ? "deferred" : finding.blocked_by?.length ? "blocked" : "unresolved");
        const traceId = finding.scenario_trace_id;
        const matchingWorkflow = traceId && workflows.find(([, workflow]) => workflow.traces.some(item => item.scenario_id === traceId));
        const active = activeQuestionId && status === "question_open" && disposition?.question_id === activeQuestionId;
        return <details className="review-finding" key={finding.decision_id}>
          <summary>{finding.critical && <strong className="review-critical">Critical · </strong>}{finding.question}
            <small className="muted"> · {findingLabels[status]}</small></summary>
          <div className="stack compact">
            <div className="actions"><strong>{findingLabels[status]}</strong>
              <Badge value={`${finding.severity} risk`}/><span className="muted small">{label(finding.owner)}</span></div>
            <p>{finding.rationale}</p>
            {finding.scenario_detail && <p>{finding.scenario_detail}</p>}
            {Boolean(finding.blocked_by?.length) && <p>Waiting on {finding.blocked_by?.map(label).join(", ")}.</p>}
            <EvidenceList ids={finding.evidence_ids ?? []} evidence={evidence}/>
            {(matchingWorkflow || active) && <div className="actions">
              {matchingWorkflow && <button type="button" onClick={() => {
                setSelection({ workflow: matchingWorkflow[0], trace: traceId ?? undefined });
                heading.current?.focus();
              }}>View scenario trace</button>}
              {active && <button type="button" onClick={() => document.getElementById(`question-${activeQuestionId}`)?.focus()}>Go to current question</button>}
            </div>}
          </div>
        </details>;
      })}
    </section>
    {resolved.length > 0 && <details>
      <summary>Resolved follow-ups ({resolved.length})</summary>
      <ul>{resolved.map(item => <li key={item.question_id}>{item.question}</li>)}</ul>
    </details>}
    {result.modules.length > 0 && <details>
      <summary>Suggested implementation areas</summary>
      <ul>{result.modules.map(item => <li key={`${item.triggering_requirement_id}:${item.name}`}>{item.name}</li>)}</ul>
    </details>}
    {!!result.novel_workflow_review?.candidates.length && <details>
      <summary>Provisional scenario ideas</summary>
      <ul className="stack compact">{result.novel_workflow_review.candidates.map(item => <li key={`${item.trigger_evidence_id}:${item.question}`}>
        <p>{item.scenario}</p><p>{item.question}</p><EvidenceList ids={item.evidence_ids} evidence={evidence}/>
      </li>)}</ul>
    </details>}
  </div>;
}

function TraceDiagram({ trace }: { trace: ScenarioTrace }) {
  return <div className="stack compact">
    <p><strong>Outcome</strong> {label(trace.outcome)}</p>
    {trace.steps.length > 0 ? <ol className="review-trace" aria-label="Recorded workflow transitions">
      {trace.steps.map((step, index) => <li key={index}>
        <div><strong>{label(step.state)}</strong>
          <span className="muted small">{label(step.actor)} · {label(step.event)}</span>
          {step.next_state && <strong><span aria-hidden="true">→ </span>{label(step.next_state)}</strong>}
        </div>
      </li>)}
    </ol> : <p>The trace contains an outcome without recorded transitions.</p>}
    {trace.fields.length > 0 && <p className="muted small">Policy fields · {trace.fields.map(label).join(", ")}</p>}
  </div>;
}

function EvidenceList({ ids, evidence, title = "Client evidence" }: { ids: string[]; evidence: ReviewEvidence; title?: string }) {
  const keys = [...new Set(ids)];
  if (!keys.length) return null;
  return <div className="stack compact">
    <strong>{title}</strong>
    {keys.map(id => {
      const quote = evidence[id];
      return quote && <blockquote className="review-evidence" key={id}><p className="preserve">{quote.quote}</p>
        <span className="muted small">{quote.current ? "Current evidence" : "Earlier evidence"} · Requirement version {quote.requirement_version}</span>
      </blockquote>;
    })}
    {keys.some(id => !evidence[id]) && <p className="muted small">Some cited evidence is unavailable.</p>}
  </div>;
}
