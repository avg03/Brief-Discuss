import { StrictMode, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ApiError, optional, projectApi, request } from "./api";
import type { Access, Brief, Quality, Question, Requirement, Workflow } from "./api";
import { Badge, BriefContent, briefText, Icon, label, Notice, QuestionCard, RequirementCard } from "./components";
import { Delivery, download, ShareView } from "./delivery";
import { Intake } from "./intake";
import freelancerGuide from "./assets/freelancer-cutout.png";
import freelancerWalk from "./assets/freelancer-walk.webp";
import "./style.css";

const storageKey = "briefready.owner";
const statusNames = ["confirmed", "unclear", "missing"] as const;
const automaticProgress: Record<string, string | undefined> = {
  compile_primary: "Reviewing your request and all answers…",
  generate_brief: "Preparing your project brief…",
  run_simulation: "Reviewing how to build your project…",
  plan_secondary: "Preparing freelancer follow-up questions…",
  run_quality: "Checking brief quality…",
};
type Snapshot = {
  project: { raw_request: string; version: number; secondary_stopped: boolean };
  workflow: Workflow; requirements: Requirement[]; questions: Question[]; brief: Brief | null;
  quality: Quality | null;
};
function savedAccess(): Access | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(storageKey) ?? "null") as Access | null;
    return value?.project_id && value.owner_token ? value : null;
  } catch { return null; }
}
async function load(access: Access): Promise<Snapshot> {
  const api = projectApi(access);
  const [project, workflow, requirements, questions, brief, quality] = await Promise.all([
    api<Snapshot["project"]>(""),
    api<Workflow>("/workflow"), api<Requirement[]>("/requirements"), api<Question[]>("/questions"),
    optional(api<Brief>("/brief")), optional(api<Quality>("/quality")),
  ]);
  return { project, workflow, requirements, questions, brief, quality };
}

function Workspace() {
  const [access, setAccess] = useState<Access | null>(savedAccess);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [busy, setBusy] = useState(Boolean(access));
  const [busyText, setBusyText] = useState("Opening project…");
  const [thinking, setThinking] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [briefOpen, setBriefOpen] = useState(false);
  const [preview, setPreview] = useState<{ versionId: string; blob: File } | null>(null);
  const [filter, setFilter] = useState<"all" | Requirement["status"]>("all");
  const [edit, setEdit] = useState<string | null>(null);
  const [ackDraft, setAckDraft] = useState(false);
  const [ackQuality, setAckQuality] = useState(false);
  const [showAccess, setShowAccess] = useState(false);
  const [focusBrief, setFocusBrief] = useState(false);

  function remember(value: Access) {
    setAccess(value);
    try { sessionStorage.setItem(storageKey, JSON.stringify(value)); } catch { /* Access remains usable in memory. */ }
  }
  function closeProject() {
    setAccess(null); setSnapshot(null); setBriefOpen(false); setPreview(null); setEdit(null);
    setShowAccess(false); setAckDraft(false); setAckQuality(false);
    setFilter("all"); setError(""); setNotice(""); setFocusBrief(false);
    try { sessionStorage.removeItem(storageKey); } catch { /* Storage is optional. */ }
  }
  useEffect(() => {
    let active = true;
    const saved = savedAccess();
    if (saved) load(saved).then(value => {
      if (!active) return;
      setSnapshot(value);
      return advanceWorkspace(saved, value, () => active).then(updated => {
        if (active) setSnapshot(updated);
      });
    }).catch((cause: unknown) => {
      if (active) setError(cause instanceof Error ? cause.message : "Could not reopen the project.");
    }).finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, []);

  async function run(task: () => Promise<void>, progress = "Saving your changes…") {
    setBusyText(progress);
    setBusy(true); setError(""); setNotice("");
    try { await task(); return true; }
    catch (cause) { setError(cause instanceof Error ? cause.message : "Something went wrong."); return false; }
    finally { setBusy(false); }
  }
  async function open(value: Access) {
    await run(async () => {
      const loaded = await load(value);
      remember(value); setSnapshot(loaded);
      setSnapshot(await advanceWorkspace(value, loaded));
    }, "Opening project…");
  }
  async function advanceWorkspace(value: Access, current: Snapshot, active = () => true) {
    const api = projectApi(value);
    if (current.workflow.next_action === "plan_primary") {
      setBusyText("Preparing tailored questions…");
      await api("/questions/plan", {
        method: "POST", body: { expected_project_version: current.workflow.project_version },
      });
      current = await load(value);
      if (active()) setSnapshot(current);
    }
    const progress = automaticProgress[current.workflow.next_action];
    if (!progress || !active()) return current;
    function showStage(action: string) {
      const message = automaticProgress[action];
      if (message) setBusyText(message);
      setThinking(action === "run_simulation");
    }

    let advancing = true;
    let statusTimer: number | undefined;
    async function refreshStage() {
      try {
        const { next_action } = await api<Workflow>("/workflow");
        if (advancing && active()) showStage(next_action);
      } catch { /* The advance request handles actionable errors. */ }
      if (advancing && active()) statusTimer = window.setTimeout(refreshStage, 1500);
    }
    showStage(current.workflow.next_action);
    statusTimer = window.setTimeout(refreshStage, 1500);
    try {
      await api("/workflow/advance", {
        method: "POST", body: { expected_project_version: current.workflow.project_version },
      });
      const updated = await load(value);
      return updated;
    } catch (cause) {
      if (active()) {
        try {
          const saved = await load(value);
          if (active()) setSnapshot(saved);
        } catch { /* The original error still explains why advancement stopped. */ }
      }
      throw cause;
    } finally {
      advancing = false;
      window.clearTimeout(statusTimer);
      if (active()) setThinking(false);
    }
  }
  async function extract(value: Access, current: Snapshot) {
    await projectApi(value)("/extract", {
      method: "POST", body: { expected_project_version: current.workflow.project_version },
    });
    const extracted = await load(value);
    setSnapshot(extracted);
    setSnapshot(await advanceWorkspace(value, extracted));
  }
  async function create(source: string) {
    await run(async () => {
      const value = await request<Access>("/api/projects", { method: "POST", body: { raw_request: source } });
      remember(value);
      const created = await load(value);
      setSnapshot(created);
      await extract(value, created);
    }, "Preparing tailored questions…");
  }
  async function write<T>(path: string, { method = "POST", fields = {}, headers, continueWorkflow = false, projectVersion = true, after }: {
    method?: string; fields?: object; headers?: Record<string, string>; continueWorkflow?: boolean; projectVersion?: boolean;
    after?: (value: T) => void;
  } = {}) {
    if (!access || !snapshot) return false;
    return run(async () => {
      const api = projectApi(access);
      try {
        const body = { ...fields, ...(projectVersion ? { expected_project_version: snapshot.workflow.project_version } : {}) };
        const result = await api<T>(path, { method, body, headers });
        after?.(result);
        if (continueWorkflow) setBusyText("Checking what comes next…");
        const turn = path.endsWith("/answers") ? result as {
          workflow?: Workflow; completed_question?: Question; next_question?: Question;
        } : undefined;
        let updated: Snapshot;
        if (turn?.workflow && turn.completed_question) {
          const completed = turn.completed_question;
          const questions = snapshot.questions.map(question => question.id === completed.id ? completed : question);
          if (turn.next_question && !questions.some(question => question.id === turn.next_question?.id)) {
            questions.push(turn.next_question);
          }
          updated = { ...snapshot, questions, workflow: turn.workflow,
            project: { ...snapshot.project, version: turn.workflow.project_version } };
        } else {
          updated = await load(access);
        }
        setSnapshot(updated);
        if (continueWorkflow) setSnapshot(await advanceWorkspace(access, updated));
      } catch (cause) {
        if (cause instanceof ApiError && [409, 503].includes(cause.status)) {
          try { setSnapshot(await load(access)); } catch { /* Keep the original error. */ }
        }
        throw cause;
      }
    });
  }
  function copy(value: string) {
    void run(async () => { await navigator.clipboard.writeText(value); setNotice("Copied to clipboard."); });
  }
  const openQuestions = snapshot?.questions.filter(question => question.state === "open") ?? [];
  const activeQuestion = openQuestions[0];
  const activeQuestionId = activeQuestion?.id;
  const focusedQuestion = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!busy && activeQuestionId !== focusedQuestion.current) {
      focusedQuestion.current = activeQuestionId;
      if (activeQuestionId) document.getElementById(`question-${activeQuestionId}`)?.focus();
    }
  }, [activeQuestionId, busy]);
  const brief = snapshot?.brief ?? null;
  useEffect(() => {
    if (brief && focusBrief && !busy) {
      document.getElementById("brief-result-heading")?.focus();
      setFocusBrief(false);
    }
  }, [brief, busy, focusBrief]);
  const reviewReady = snapshot?.workflow.next_action === "review_brief" && brief?.origin === "generated" && brief.review_status === "unreviewed";
  const readyQuality = snapshot?.quality && !snapshot.quality.stale ? snapshot.quality.report : null;
  const needsIncomplete = Boolean(brief?.incomplete || readyQuality?.summary.unresolved_count);
  const needsUnknown = Boolean(readyQuality && (readyQuality.semantic_review_status !== "complete" || readyQuality.summary.unknown_count));
  const mustRegenerate = snapshot?.workflow.next_action === "generate_brief";

  function scopePanel(data: Snapshot) {
    const current = data.requirements.filter(item => !item.resolved_gap);
    const resolved = data.requirements.filter(item => item.resolved_gap);
    const visible = current.filter(item => filter === "all" || item.status === filter);
    return <details className="disclosure"><summary>Scope and evidence <span className="muted">{current.length} requirements</span></summary>
      <div className="stack compact">
        <div className="filters" aria-label="Filter requirements">
          <button aria-pressed={filter === "all"} onClick={() => setFilter("all")}>All <span>{current.length}</span></button>
          {statusNames.map(status => <button key={status} aria-pressed={filter === status} onClick={() => setFilter(status)}>{label(status)} <span>{current.filter(item => item.status === status).length}</span></button>)}
        </div>
        {visible.map(item => <RequirementCard key={item.id} item={item} source={data.project.raw_request} busy={busy}
          save={(text, status) => write(`/requirements/${item.id}`, { method: "PATCH", projectVersion: false, continueWorkflow: true, fields: { text, status, expected_version: item.version, confirm_as_client: status === "confirmed" } })}/>)}
        {!visible.length && <p className="muted">No requirements in this view.</p>}
        {resolved.length > 0 && <details><summary>Earlier gaps resolved by client evidence ({resolved.length})</summary><ul>{resolved.map(item => <li key={item.id}>{item.text}</li>)}</ul></details>}
      </div>
    </details>;
  }

  function reviewPanels(data: Snapshot) {
    return <div className="stack">
      <section id="project-brief" className="card item-card stack elevated">
        <header className="actions spread brief-header"><div className="stack compact"><div className="actions"><h2 id="project-brief-heading" tabIndex={-1}>Your project brief</h2>{brief && <Badge value={brief.incomplete ? "incomplete" : brief.review_status}/>}</div><p className="muted">{brief ? `Version ${brief.version} · ${label(brief.review_status)}` : "Create a draft from the current scope and answers."}</p></div>
          {brief && edit === null && <div className="actions"><button disabled={busy} onClick={() => setEdit(brief.content_markdown)}>Edit draft</button><button disabled={busy} onClick={() => copy(briefText(brief.content_markdown))}>Copy brief</button></div>}
          {data.workflow.client_details_ready_to_ask && <button disabled={busy} onClick={() => void write("/questions/plan", { fields: { mode: "details" } })}>Complete client details</button>}
          {data.workflow.scope_refinement_available && <button disabled={busy} onClick={() => void write("/questions/plan", { fields: { mode: "refine" } })}>Refine project scope</button>}
        </header>
        {brief && mustRegenerate && <p className="notice">The scope has changed. Regenerate the draft to include the latest decisions.</p>}
        {brief && (edit === null ? <BriefContent markdown={brief.content_markdown}/> :
          <form className="stack compact" onSubmit={event => {
            event.preventDefault();
            void write("/brief", { method: "PATCH", fields: { content_markdown: edit }, after: () => setEdit(null) });
          }}>
            <label>Edit brief Markdown<textarea className="editor" value={edit} onChange={event => setEdit(event.target.value)} required maxLength={100000}/></label>
            <p className="muted">Manual edits save as an unreviewed draft. Reconcile changes in Scope & evidence and regenerate before approval.</p>
            <div className="actions"><button className="primary" disabled={busy || !edit.trim()}>Save draft edit</button><button type="button" onClick={() => setEdit(null)}>Cancel</button></div>
          </form>)}
        <div className="actions">
          <button className={brief ? "" : "primary"} disabled={busy || edit !== null} onClick={() => void write("/brief", { continueWorkflow: true, after: () => { setAckDraft(false); setAckQuality(false); } })}>{brief ? "Regenerate from scope" : "Generate brief"}</button>
        </div>
        {brief && scopePanel(data)}
        {reviewReady && !mustRegenerate && <form className="stack compact" onSubmit={event => { event.preventDefault(); void write("/brief/review", {
          fields: { confirm_review: true, allow_incomplete: ackDraft }, continueWorkflow: true, after: () => { setAckDraft(false); setAckQuality(false); },
        }); }}>
          {brief?.incomplete && <label className="checkline"><input type="checkbox" required checked={ackDraft} onChange={event => setAckDraft(event.target.checked)}/>I acknowledge the unresolved items in this draft.</label>}
          <button disabled={busy || edit !== null || (brief?.incomplete && !ackDraft)}>Confirm I reviewed this draft</button>
        </form>}
      </section>
      {brief && <details className="disclosure card item-card">
        <summary>Quality audit</summary><div className="stack compact"><p className="muted">Check requirement wording, evidence, and whether this draft matches the current scope.</p>
        {data.quality && <div className="stack compact">
          <div className="actions"><Badge value={data.quality.stale ? "stale" : data.quality.report.document_audit_status}/><span className="muted">Semantic review: {label(data.quality.report.semantic_review_status)}</span></div>
          <p>{data.quality.report.summary.unresolved_count} unresolved · {data.quality.report.summary.unknown_count} unknown checks</p>
          {[...data.quality.report.document_issues, ...data.quality.report.summary.blockers].map((issue, index) => <p className="finding" key={index}>{issue}</p>)}
          {data.quality.report.audits.map(item => <details key={item.requirement_id}><summary>{data.requirements.find(requirement => requirement.id === item.requirement_id)?.text ?? "Earlier requirement"}</summary>
            <ul className="criteria">{item.criteria.map(criterion => <li key={criterion.characteristic}><strong>{label(criterion.characteristic)}</strong><Badge value={criterion.outcome}/><p>{criterion.reason}</p></li>)}</ul></details>)}
        </div>}
        {data.workflow.next_action === "finalize_draft" && brief?.review_status === "reviewed_draft" && readyQuality?.finalization_allowed && <form className="stack compact" onSubmit={event => {
          event.preventDefault();
          void write("/brief/finalize", { fields: { confirm_finalize: true, allow_incomplete: ackDraft, acknowledge_unknown_quality: ackQuality } });
        }}>
          {needsIncomplete && <label className="checkline"><input type="checkbox" required checked={ackDraft} onChange={event => setAckDraft(event.target.checked)}/>Finalize with unresolved items labeled incomplete.</label>}
          {needsUnknown && <label className="checkline"><input type="checkbox" required checked={ackQuality} onChange={event => setAckQuality(event.target.checked)}/>I acknowledge the remaining unknown quality results.</label>}
          <button className="primary" disabled={busy || (needsIncomplete && !ackDraft) || (needsUnknown && !ackQuality)}>Finalize draft</button>
        </form>}
      </div></details>}
    </div>;
  }

  const briefReady = Boolean(brief && !activeQuestion && ["review_brief", "finalize_draft", "complete", "reconcile_manual_edit"].includes(snapshot?.workflow.next_action ?? ""));
  async function openBrief() {
    if (!access || !brief) return;
    setBriefOpen(true);
    setFocusBrief(true);
    if (preview?.versionId === brief.id) return;
    await run(async () => {
      const file = await projectApi(access)<File>("/brief/pdf", { file: true });
      if (file.type !== "application/pdf") throw new Error("The PDF preview is unavailable. You can still read or copy the text below.");
      setPreview({ versionId: brief.id, blob: file });
    }, "Preparing PDF preview…");
  }
  function exportBrief(kind: "pdf" | "text") {
    if (!access) return;
    const finalPdf = kind === "pdf" && brief?.validation_status === "validated" && brief.review_status === "finalized_draft";
    void run(async () => {
      const file = await projectApi(access)<File>(`/brief/${kind}${finalPdf ? "?mode=final" : ""}`, { file: true });
      download(file, kind === "pdf" ? file.name || "Project Brief.pdf" : "BriefReady_Project_Brief.txt");
    }, "Preparing download…");
  }

  return <><div className="boutique-scene" aria-hidden="true"/>
    <div className="app boutique-workspace" inert={busy} aria-busy={busy}>
    <a className="skip" href="#main">Skip to content</a>
    <main id="main" className="section stack" tabIndex={-1}>
      <div className="workspace-stage">
        <div className="workspace-guide" aria-hidden="true">
          <img src={freelancerGuide} alt="" />
        </div>
      <section className="workspace-box stack" aria-label="Project workspace">
        <header className="workspace-brand actions spread">
          <span className="brand"><span className="brand-mark"><Icon name="file" size={18}/></span>BriefReady</span>
          {access && <button className="quiet" onClick={() => setShowAccess(!showAccess)} aria-expanded={showAccess} aria-controls="owner-panel">Owner access</button>}
        </header>
        {!access && <div className="page-heading"><h1>Tell us about your project.</h1><p>Describe your website or online store to start your project brief.</p></div>}
      {access && showAccess && <section id="owner-panel" className="card item-card stack compact">
        <h2>Owner access</h2><p className="muted">Keep this file private. It contains the project ID and owner token needed to reopen the brief.</p>
        <div className="actions"><button onClick={() => download(new Blob([JSON.stringify(access, null, 2)], { type: "application/json" }), "briefready-owner-access.json")}>Save owner access</button><button onClick={() => {
          if (window.confirm("Close this project and start over? Save your owner access file first to reopen it later.")) closeProject();
        }} disabled={busy}>Start over</button></div>
      </section>}
      <Notice message={error} error/><Notice message={notice}/>
      {!access && <Intake busy={busy} create={source => void create(source)} open={value => void open(value)}/>}
      {access && !snapshot && !busy && <div className="actions"><button onClick={() => void open(access)}>Retry opening project</button><button onClick={closeProject}>Close project</button></div>}
      {snapshot && <>
        <details className="request-summary">
          <summary><span><strong>Your original request</strong><span className="request-preview">{snapshot.project.raw_request}</span></span><span className="request-toggle"><span className="show-request">Show request</span><span className="hide-request">Hide request</span> <Icon name="chevron" size={16}/></span></summary>
          <p className="preserve divided">{snapshot.project.raw_request}</p>
        </details>
        {snapshot.workflow.notes.map(note => <Notice key={note} message={note}/>)}
        {snapshot.workflow.next_action === "extract" && !busy && <section className="card item-card stack compact">
          <h2>Prepare your brief</h2>
          <p id="prepare-ai-disclosure" className="muted small">Preparing questions sends your request to the configured AI provider.</p>
          <button className="primary" aria-describedby="prepare-ai-disclosure" onClick={() => { if (access) void run(() => extract(access, snapshot), "Preparing tailored questions…"); }}>Prepare follow-up questions <Icon name="arrow" size={16}/></button>
        </section>}
        {snapshot.questions.some(item => item.state !== "open") && <details className="disclosure history">
          <summary>Earlier answers <span className="muted">{snapshot.questions.filter(item => item.state !== "open").length}</span></summary>
          <div className="stack compact">{snapshot.questions.filter(item => item.state !== "open").map(item => <div className="card history-row" key={item.id}>
            <div><strong>{item.prompt}</strong><p className="preserve muted">{item.answer ?? "To be confirmed"}</p></div><Badge value={item.state === "deferred" ? "deferred" : "saved"}/>
          </div>)}</div>
        </details>}
        {activeQuestion && <QuestionCard key={activeQuestion.id} item={activeQuestion} index={snapshot.questions.filter(item => item.phase === activeQuestion.phase && item.state !== "open").length}
          total={snapshot.questions.filter(item => item.phase === activeQuestion.phase).length} busy={busy}
          save={(value, key) => write(`/questions/${activeQuestion.id}/answers`, { fields: { raw_text: value }, headers: { "Idempotency-Key": key }, continueWorkflow: true })}
          defer={() => void write(`/questions/${activeQuestion.id}/defer`, { continueWorkflow: true })}/>}
        {snapshot.workflow.next_action === "plan_primary" && !activeQuestion && !busy && <section className="card item-card stack compact">
          <h2>Follow-up questions</h2><p className="muted">Continue with the next few decisions about your project.</p>
          <button className="primary" onClick={() => void write("/questions/plan", { continueWorkflow: true })}>Prepare questions <Icon name="arrow" size={16}/></button>
        </section>}
        {!snapshot.brief && (activeQuestion?.phase === "primary" || snapshot.workflow.next_action === "plan_primary") &&
          <button className="quiet" disabled={busy} onClick={() => void write("/questions/stop", { continueWorkflow: true })}>Continue to freelancer review</button>}
        {!busy && access && automaticProgress[snapshot.workflow.next_action] && <button type="button" className="primary"
          onClick={() => void run(async () => { setSnapshot(await advanceWorkspace(access, snapshot)); })}>
          Continue preparing brief <Icon name="arrow" size={16}/>
        </button>}
        {!snapshot.project.secondary_stopped && (activeQuestion?.phase === "secondary" || snapshot.workflow.next_action === "plan_secondary") &&
          <button className="quiet" disabled={busy} onClick={() => void write("/secondary/stop", { continueWorkflow: true })}>Stop follow-up questions</button>}
        {snapshot.workflow.next_action === "review_requirements" && scopePanel(snapshot)}
        {briefReady && <div className="actions spread workspace-ready">
          <h1>{brief?.validation_status === "validated" && !brief.incomplete ? "Your brief is ready." : "Your draft is ready."}</h1>
          <button type="button" className="primary" aria-controls="brief-result" aria-expanded={briefOpen} onClick={() => void openBrief()}>
            {briefOpen ? "View brief" : "Get brief"} <Icon name="arrow" size={17}/>
          </button>
        </div>}
      </>}
      </section>
      </div>
      {snapshot && brief && briefOpen && !activeQuestion && <section id="brief-result" className="brief-result stack" aria-label="Generated brief">
        <Delivery brief={brief} busy={busy} pdf={preview?.versionId === brief.id ? preview.blob : null}
          exportBrief={exportBrief} previewPdf={() => void openBrief()} copy={copy}/>
        <details className="card disclosure result-review"><summary>Review and edit brief</summary>{reviewPanels(snapshot)}</details>
      </section>}
    </main>
  </div>{busy && <div className="loading-overlay boutique-loading">
    <div className={thinking ? "loading-guide thinking-guide" : "loading-guide"} aria-hidden="true">
      {thinking ? <>
        <img src={freelancerGuide} alt="" />
        <span className="thought-dots">…</span>
      </> : <div className="walking-guide"><img src={freelancerWalk} alt="" /></div>}
    </div>
    <strong className="card loading" role="status">{busyText}</strong>
  </div>}</>;
}

const root = document.getElementById("root");
if (!root) throw new Error("Root element is missing");
const sharePath = /^\/share\/([^/]+)\/?$/.exec(location.pathname);
createRoot(root).render(<StrictMode>{sharePath ? <ShareView id={sharePath[1]}/> : <Workspace/>}</StrictMode>);
