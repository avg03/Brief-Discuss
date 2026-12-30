import { StrictMode, useEffect, useEffectEvent, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ApiError, needsReconciliation, optional, projectApi, request } from "./api";
import type { Access, Brief, Quality, Question, Requirement, TrialStatus, Workflow } from "./api";
import { Badge, BrandIdentity, BriefContent, briefText, Icon, label, Notice, QuestionCard, RequirementCard } from "./components";
import { BriefHistory, Delivery, download, ShareView } from "./delivery";
import { Intake } from "./intake";
import { InviteGate, PublicEntry } from "./invite";
import { LivingBriefEditor } from "./living-brief";
import { Conversation, conversationEnabled } from "./conversation";
import { ReviewDoubtCard, useInGapDoubt } from "./review-doubt";
import { Recommendations } from "./recommendations";
import { setSpeechMuted, stopAudio, unlockPlaybackSession, useSpeechMute, voiceSessionId } from "./audio";
import { SpeechControllerProvider, useSpeechController } from "./speech-controller";
import { managedSpeechEnabled } from "./speech-mode";
import freelancerGuide from "./assets/freelancer-cutout.png";
import freelancerWalk from "./assets/freelancer-walk.webp";
import "./style.css";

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
function savedAccess(storageKey: string | null): Access | null {
  if (storageKey === null) return null;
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

function Workspace({ accountId, logout, trial }: { accountId?: string; logout: () => void; trial: TrialStatus | null }) {
  const storageKey = accountId ? `briefready.owner.${accountId}` : null;
  const [access, setAccess] = useState<Access | null>(() => savedAccess(storageKey));
  return <SpeechControllerProvider access={managedSpeechEnabled && storageKey ? access ?? undefined : undefined}>
    <ProjectWorkspace access={access} setAccess={setAccess} storageKey={storageKey} logout={logout} trial={trial}/>
  </SpeechControllerProvider>;
}

function ProjectWorkspace({ access, setAccess, storageKey, logout, trial }: {
  access: Access | null; setAccess: (value: Access | null) => void; storageKey: string | null; logout: () => void; trial: TrialStatus | null;
}) {
  const guest = storageKey === null;
  const retentionHours = trial?.retention_hours;
  const trialMessage = !trial ? "Checking public project availability…" : {
    open: "", disabled: "Public project creation is currently disabled.",
    unavailable: "The public trial is temporarily unavailable.",
    budget_exhausted: "The public trial has reached its testing budget.",
  }[trial.state];
  const activeAccess = useRef(access);
  const busyRef = useRef(Boolean(access));
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [busy, setBusy] = useState(Boolean(access));
  const [busyText, setBusyText] = useState("Opening project…");
  const [thinking, setThinking] = useState(false);
  const [reviewStage, setReviewStage] = useState<{ projectId: string; version: number } | null>(null);
  const [conversationBusy, setConversationBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [briefOpen, setBriefOpen] = useState(false);
  const [preview, setPreview] = useState<{ versionId: string; blob: File } | null>(null);
  const [filter, setFilter] = useState<"all" | "open" | Requirement["status"]>("all");
  const briefReview = useRef<HTMLDetailsElement>(null);
  const briefScope = useRef<HTMLDetailsElement>(null);
  const [edit, setEdit] = useState<string | null>(null);
  const [ackDraft, setAckDraft] = useState(false);
  const [ackQuality, setAckQuality] = useState(false);
  const [showAccess, setShowAccess] = useState(false);
  const [focusBrief, setFocusBrief] = useState(false);
  const [acknowledging, setAcknowledging] = useState(false);
  const acknowledgementTimer = useRef<number>(undefined);
  const muted = useSpeechMute();
  const speech = useSpeechController();
  const upgraded = Boolean(snapshot?.workflow.intelligence_upgrade);
  useEffect(() => () => window.clearTimeout(acknowledgementTimer.current), []);

  function acknowledgeDoubt() {
    if (!upgraded) return;
    setAcknowledging(true);
    window.clearTimeout(acknowledgementTimer.current);
    acknowledgementTimer.current = window.setTimeout(() => setAcknowledging(false), 2000);
  }

  function remember(value: Access) {
    activeAccess.current = value;
    setAccess(value);
    if (storageKey) {
      try { sessionStorage.setItem(storageKey, JSON.stringify(value)); } catch { /* Access remains usable in memory. */ }
    }
  }
  function closeProject() {
    stopAudio();
    activeAccess.current = null;
    setAccess(null); setSnapshot(null); setBriefOpen(false); setPreview(null); setEdit(null);
    setShowAccess(false); setAckDraft(false); setAckQuality(false);
    setFilter("all"); setError(""); setNotice(""); setFocusBrief(false);
    if (storageKey) {
      try { sessionStorage.removeItem(storageKey); } catch { /* Storage is optional. */ }
    }
  }
  useEffect(() => {
    let active = true;
    const saved = savedAccess(storageKey);
    if (saved) {
      busyRef.current = true;
      load(saved).then(value => {
        if (!active) return;
        setSnapshot(value);
        return advanceWorkspace(saved, value, () => active).then(updated => {
          if (active) setSnapshot(updated);
        });
      }).catch((cause: unknown) => {
        if (active) setError(cause instanceof Error ? cause.message : "Could not reopen the project.");
      }).finally(() => {
        if (active) {
          busyRef.current = false;
          setBusy(false);
        }
      });
    } else {
      busyRef.current = false;
    }
    return () => { active = false; };
  }, [storageKey]);

  async function run(task: () => Promise<void>, progress = "Saving your changes…") {
    if (busyRef.current) return false;
    busyRef.current = true;
    setBusyText(progress);
    setBusy(true); setError(""); setNotice("");
    try { await task(); return true; }
    catch (cause) { setError(cause instanceof Error ? cause.message : "Something went wrong."); return false; }
    finally { busyRef.current = false; setBusy(false); }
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
    function showStage(action: string, revision: number) {
      const message = automaticProgress[action];
      if (message) setBusyText(message);
      setThinking(action === "run_simulation");
      setReviewStage(prev => {
        if (!conversationEnabled || !["compile_primary", "run_simulation", "run_quality"].includes(action)) return null;
        if (prev?.projectId === value.project_id && prev.version === revision) return prev;
        return { projectId: value.project_id, version: revision };
      });
    }

    let advancing = true;
    let statusTimer: number | undefined;
    async function refreshStage() {
      try {
        const { next_action, project_version } = await api<Workflow>("/workflow");
        if (advancing && active()) {
          showStage(next_action, project_version);
          if (conversationEnabled && next_action === "answer_secondary") {
            const live = await load(value);
            if (advancing && active() && live.questions.some(item => item.state === "open" && item.planning?.workflow_doubt_id)) {
              setSnapshot(live);
            }
          }
        }
      } catch { /* The advance request handles actionable errors. */ }
      if (advancing && active()) statusTimer = window.setTimeout(refreshStage, 1500);
    }
    showStage(current.workflow.next_action, current.workflow.project_version);
    statusTimer = window.setTimeout(refreshStage, 1500);
    try {
      try {
        await api("/workflow/advance", {
          method: "POST", body: { expected_project_version: current.workflow.project_version },
        });
      } catch (cause) {
        if (!needsReconciliation(cause)) throw cause;
        const saved = await load(value);
        if (active()) setSnapshot(saved);
        if (!automaticProgress[saved.workflow.next_action]) return saved;
        throw cause;
      }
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
      if (active()) { setThinking(false); setReviewStage(null); }
    }
  }
  async function extract(value: Access, current: Snapshot) {
    try {
      await projectApi(value)("/extract", {
        method: "POST", body: { expected_project_version: current.workflow.project_version },
      });
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        const synced = await load(value);
        if (synced.workflow.next_action !== "extract") {
          setSnapshot(synced);
          setSnapshot(await advanceWorkspace(value, synced));
          return;
        }
      }
      throw cause;
    }
    const extracted = await load(value);
    setSnapshot(extracted);
    setSnapshot(await advanceWorkspace(value, extracted));
  }
  async function create(source: string, recognized?: string) {
    unlockPlaybackSession();
    await run(async () => {
      const value = await request<Access>("/api/projects", {
        method: "POST", guest, body: { raw_request: source, recognized_text: recognized },
      });
      if (guest) value.guest = true;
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
    if (!access || !snapshot || busy) return false;
    return run(async () => {
      const api = projectApi(access);
      try {
        const body = { ...fields, ...(projectVersion ? { expected_project_version: snapshot.workflow.project_version } : {}) };
        const send = () => api<T>(path, { method, body, headers });
        const isAnswer = path.endsWith("/answers") && Boolean(headers?.["Idempotency-Key"]);
        let result: T;
        try {
          result = await send();
        } catch (cause) {
          // Replay only a keyed answer with the exact original request after an uncertain response.
          if (!isAnswer || !needsReconciliation(cause) ||
              !(cause instanceof ApiError) || ![0, 408, 502, 504].includes(cause.status)) throw cause;
          const saved = await load(access);
          setSnapshot(saved);
          result = await send();
        }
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
        if (needsReconciliation(cause)) {
          try { setSnapshot(await load(access)); } catch { /* Keep the original error. */ }
        }
        throw cause;
      }
    });
  }
  function copy(value: string) {
    void run(async () => { await navigator.clipboard.writeText(value); setNotice("Copied to clipboard."); });
  }
  function saveQuestion(questionId: string, value: string, key: string, recognized: string,
    presentation?: { doubtId: string; sessionId: string; revision: number }) {
    return write(`/questions/${questionId}/answers`, {
      fields: { raw_text: value,
        ...(recognized && access ? { voice: { recognized_text: recognized, session_id: voiceSessionId(access.project_id) } } : {}),
        ...(presentation ? { conversation_doubt: { doubt_id: presentation.doubtId, session_id: presentation.sessionId },
          expected_project_version: presentation.revision } : {}),
      }, headers: { "Idempotency-Key": key }, continueWorkflow: true, projectVersion: !presentation,
    });
  }
  const openQuestions = snapshot?.questions.filter(question => question.state === "open") ?? [];
  const activeQuestion = openQuestions[0];
  const questionGroup = snapshot?.questions.filter(item => item.phase === activeQuestion?.phase &&
    item.planning?.living_proposal_id === activeQuestion?.planning?.living_proposal_id) ?? [];
  const activeQuestionId = activeQuestion?.id;
  const readQuestion = useEffectEvent(() => {
    if (!upgraded || conversationEnabled || busy || !activeQuestion || !snapshot) return;
    const origin = activeQuestion.phase === "secondary" ? "freelancer_followup" : "primary_discovery";
    speech.reportDisplayed(activeQuestion.id, snapshot.workflow.project_version, origin, activeQuestion.prompt);
    speech.speak({
      id: activeQuestion.id,
      revision: snapshot.workflow.project_version,
      origin,
      text: activeQuestion.prompt,
      auto: true,
    });
  });
  useEffect(() => { readQuestion(); }, [activeQuestionId, upgraded, busy]);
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

  const current = snapshot?.requirements.filter(item => !item.resolved_gap && !item.decision_coverage?.superseded) ?? [];
  const openItems = current.filter(item => item.status !== "confirmed");

  function reviewOpenScope() {
    if (!briefReview.current || !briefScope.current) return;
    briefReview.current.open = true;
    briefScope.current.open = true;
    setFilter("open");
    briefScope.current.querySelector("summary")?.focus();
  }

  function scopePanel(data: Snapshot, inBrief = false) {
    const resolved = data.requirements.filter(item => item.resolved_gap);
    const visible = filter === "open" ? openItems : current.filter(item => filter === "all" || item.status === filter);
    return <details className="disclosure" ref={inBrief ? briefScope : undefined}><summary>Scope and evidence <span className="muted">{current.length} requirements</span></summary>
      <div className="stack compact">
        <div className="filters" aria-label="Filter requirements">
          <button aria-pressed={filter === "all"} onClick={() => setFilter("all")}>All <span>{current.length}</span></button>
          <button aria-pressed={filter === "open"} onClick={() => setFilter("open")}>Open <span>{openItems.length}</span></button>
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
        {brief && scopePanel(data, true)}
        {reviewReady && !mustRegenerate && <form className="stack compact" onSubmit={event => { event.preventDefault(); void write("/brief/review", {
          fields: { confirm_review: true, allow_incomplete: ackDraft }, continueWorkflow: true, after: () => { setAckDraft(false); setAckQuality(false); },
        }); }}>
          {brief?.incomplete && <label className="checkline"><input type="checkbox" required checked={ackDraft} onChange={event => setAckDraft(event.target.checked)}/>I acknowledge the unresolved items in this draft.</label>}
          <button disabled={busy || edit !== null || (brief?.incomplete && !ackDraft)}>Confirm I reviewed this draft</button>
        </form>}
      </section>
      {brief && <details className="disclosure card item-card" open={upgraded || undefined}>
        <summary>{upgraded ? "Publication status" : "Quality audit"}</summary><div className="stack compact">
        {upgraded ? <p>{brief.validation_status === "validated" ? "The current brief passed independent verification."
          : brief.verification_retry_available ? "Your draft is ready, but final verification could not be completed."
            : "The current draft is available. Verified publication is pending."}</p> :
          <p className="muted">Check requirement wording, evidence, and whether this draft matches the current scope.</p>}
        {brief.verification_retry_available && <button disabled={busy}
          onClick={() => void write("/brief/verify")}>Retry independent verification</button>}
        {!upgraded && data.quality && <div className="stack compact">
          <div className="actions"><Badge value={data.quality.stale ? "stale" : data.quality.report.document_audit_status}/><span className="muted">Semantic review: {label(data.quality.report.semantic_review_status)}</span></div>
          <p>{data.quality.report.summary.unresolved_count} unresolved · {data.quality.report.summary.unknown_count} unknown checks</p>
          {[...data.quality.report.document_issues, ...data.quality.report.summary.blockers].map((issue, index) => <p className="finding" key={index}>{issue}</p>)}
          {data.quality.report.audits.map(item => <details key={item.requirement_id}><summary>{data.requirements.find(requirement => requirement.id === item.requirement_id)?.text ?? "Earlier requirement"}</summary>
            <ul className="criteria">{item.criteria.map(criterion => <li key={criterion.characteristic}><strong>{label(criterion.characteristic)}</strong><Badge value={criterion.outcome}/><p>{criterion.reason}</p></li>)}</ul></details>)}
        </div>}
        {data.workflow.next_action === "finalize_draft" && brief?.review_status === "reviewed_draft" && readyQuality?.finalization_allowed &&
          (!upgraded || brief.validation_status === "validated") && <form className="stack compact" onSubmit={event => {
          event.preventDefault();
          void write("/brief/finalize", { fields: { confirm_finalize: true, allow_incomplete: ackDraft, acknowledge_unknown_quality: ackQuality } });
        }}>
          {needsIncomplete && <label className="checkline"><input type="checkbox" required checked={ackDraft} onChange={event => setAckDraft(event.target.checked)}/>Finalize with unresolved items labeled incomplete.</label>}
          {needsUnknown && <label className="checkline"><input type="checkbox" required checked={ackQuality} onChange={event => setAckQuality(event.target.checked)}/>I acknowledge the items that still need review.</label>}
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

  async function refreshLivingBrief(continueWorkflow: boolean) {
    const sameProject = () => activeAccess.current?.project_id === access?.project_id
      && activeAccess.current?.owner_token === access?.owner_token;
    if (!access || !sameProject()) return false;
    if (continueWorkflow) {
      setBriefOpen(false); setPreview(null); setEdit(null); setAckDraft(false); setAckQuality(false);
    }
    return run(async () => {
      const updated = await load(access);
      if (!sameProject()) return;
      setSnapshot(updated);
      if (continueWorkflow) {
        const next = await advanceWorkspace(access, updated, sameProject);
        if (sameProject()) setSnapshot(next);
      }
    }, continueWorkflow ? "Refreshing the brief after your changes…" : "Refreshing the project…");
  }

  const integratedVoice = conversationEnabled && !!access && !!snapshot;
  const inGap = useInGapDoubt(
    access,
    integratedVoice && reviewStage?.projectId === access?.project_id ? reviewStage : null,
    !integratedVoice || !busy || Boolean(activeQuestion) || conversationBusy || acknowledging,
    upgraded,
  );
  const inGapActive = Boolean(integratedVoice && inGap.doubt && !activeQuestion);
  const blockingBusy = busy && !integratedVoice;
  const showDiscoverWorkspace = integratedVoice && (Boolean(activeQuestion) || inGapActive || Boolean(automaticProgress[snapshot?.workflow.next_action ?? ""]));
  const showOverlayLoader = busy && !acknowledging && !inGapActive;

  return <>
    <div className="boutique-scene workspace-scene" aria-hidden="true"/>
    <div className="app boutique-workspace" inert={blockingBusy} aria-busy={busy || acknowledging}>
    <a className="skip" href="#main">Skip to content</a>
    <main id="main" className="section stack" tabIndex={-1}>
      <div className="workspace-stage">
        <div className="workspace-guide" aria-hidden="true">
          {(!upgraded || (!busy && !acknowledging)) && <img src={freelancerGuide} alt="" />}
        </div>
      <section className="workspace-box stack" aria-label="Project workspace">
        <header className="workspace-brand actions spread">
          <BrandIdentity />
          <div className="workspace-brand-actions">
            {upgraded && speech.supported && <button className="quiet" type="button" onClick={() => setSpeechMuted(!muted)}
              aria-pressed={muted}>{muted ? "Unmute audio" : "Mute audio"}</button>}
            {access && !guest && <button className="quiet" onClick={() => setShowAccess(!showAccess)} aria-expanded={showAccess} aria-controls="owner-panel">Owner access</button>}
            <button className="quiet" type="button" onClick={() => {
              if (!guest || !access || window.confirm("Leave this trial? Download your brief first if you want to keep a copy.")) logout();
            }}>{guest ? "Leave trial" : "Sign out"}</button>
          </div>
        </header>
        {!access && <div className="page-heading"><h1>Tell us about your project.</h1><p>Describe your website or online store to start your project brief.</p></div>}
      {guest && !access && (trialMessage ? <p className="workspace-trial-note" role="status">{trialMessage}</p>
        : <p className="workspace-trial-note">Use fictional details and keep this page open to continue. {retentionHours && <>Projects expire after {retentionHours} {retentionHours === 1 ? "hour" : "hours"}.</>}</p>)}
      {access && showAccess && <section id="owner-panel" className="card item-card stack compact">
        <h2>Owner access</h2><p className="muted">Keep this file private. It contains the project ID and owner token needed to reopen the brief.</p>
        <div className="actions"><button onClick={() => download(new Blob([JSON.stringify(access, null, 2)], { type: "application/json" }), "briefready-owner-access.json")}>Save owner access</button><button onClick={() => {
          if (window.confirm("Close this project and start over? Save your owner access file first to reopen it later.")) closeProject();
        }} disabled={busy}>Start over</button></div>
      </section>}
      <Notice message={error} error/><Notice message={notice}/>
      {!access && <Intake voiceFirst={conversationEnabled} busy={busy} submissionDisabled={guest && Boolean(trialMessage)}
        create={(source, recognized) => void create(source, recognized)} open={guest ? undefined : value => void open(value)}/>}
      {access && !snapshot && !busy && <div className="actions"><button onClick={() => void open(access)}>Retry opening project</button><button onClick={closeProject}>Close project</button></div>}
      {snapshot && <>
        {!showDiscoverWorkspace && <details className="request-summary">
          <summary><span><strong>Your original request</strong><span className="request-preview">{snapshot.project.raw_request}</span></span><span className="request-toggle"><span className="show-request">Show request</span><span className="hide-request">Hide request</span> <Icon name="chevron" size={16}/></span></summary>
          <p className="preserve divided">{snapshot.project.raw_request}</p>
        </details>}
        {snapshot.workflow.notes.map(note => <Notice key={note} message={note}/>)}
        {snapshot.workflow.next_action === "extract" && !busy && <section className="card item-card stack compact">
          <h2>Prepare your brief</h2>
          <p id="prepare-ai-disclosure" className="muted small">Preparing questions sends your request to the configured AI provider.</p>
          <button className="primary" aria-describedby="prepare-ai-disclosure" onClick={() => { if (access) void run(() => extract(access, snapshot), "Preparing tailored questions…"); }}>Prepare follow-up questions <Icon name="arrow" size={16}/></button>
        </section>}
        {!busy && !activeQuestion && !integratedVoice && snapshot.questions.some(item => item.state !== "open") && <details className="disclosure history">
          <summary>Earlier answers <span className="muted">{snapshot.questions.filter(item => item.state !== "open").length}</span></summary>
          <div className="stack compact">{snapshot.questions.filter(item => item.state !== "open").map(item => <div className="card history-row" key={item.id}>
            <div><strong>{item.prompt}</strong><p className="preserve muted">{item.answer ?? "To be confirmed"}</p></div><Badge value={item.state === "deferred" ? "deferred" : "saved"}/>
          </div>)}</div>
        </details>}
        {activeQuestion?.pending_answer && <section className="card item-card stack compact">
          <h2>{activeQuestion.prompt}</h2>
          <p>Your answer is saved and still needs review.</p>
          <p className="preserve">{activeQuestion.pending_answer.raw_text}</p>
          <div className="actions">
            <button className="primary" disabled={busy} onClick={() => {
              const saved = activeQuestion.pending_answer!;
              void write(`/questions/${activeQuestion.id}/answers`, {
                fields: { raw_text: saved.raw_text, voice: saved.voice, conversation_doubt: saved.conversation_doubt },
                headers: { "Idempotency-Key": saved.key }, continueWorkflow: true,
              });
            }}>Retry saved answer</button>
            <button disabled={busy} onClick={() => void write(`/questions/${activeQuestion.id}/defer`, {
              continueWorkflow: true,
            })}>Skip this question</button>
          </div>
        </section>}
        {!integratedVoice && activeQuestion && !activeQuestion.pending_answer && <QuestionCard key={activeQuestion.id} item={activeQuestion} index={questionGroup.filter(item => item.state !== "open").length}
          total={questionGroup.length} busy={busy}
          save={(value, key, recognized) => saveQuestion(activeQuestion.id, value, key, recognized)}
          defer={() => void write(`/questions/${activeQuestion.id}/defer`, { continueWorkflow: true })}/>}
        {integratedVoice && access && !activeQuestion?.pending_answer && (activeQuestion || inGapActive || automaticProgress[snapshot.workflow.next_action]) &&
          <Conversation key={`conversation-${access.project_id}`} access={access}
            version={snapshot.workflow.project_version} question={activeQuestion}
            inGapDoubt={inGapActive && inGap.doubt ? {
              doubt: inGap.doubt, notifyStart: inGap.notifyStart, submit: inGap.submit, skip: inGap.skip,
            } : null}
            upgraded={upgraded} acknowledgeDoubt={acknowledgeDoubt}
            onConversationBusyChange={setConversationBusy}
            questionIndex={questionGroup.filter(item => item.state !== "open").length} questionTotal={questionGroup.length}
            workflowBusy={busy} workflowMessage={busyText} saveAnswer={saveQuestion}
            presentDoubtAnswer={(questionId, value, key, recognized, doubtId, sessionId, revision) =>
              saveQuestion(questionId, value, key, recognized, { doubtId, sessionId, revision })}
            deferAnswer={(questionId, revision) => write(`/questions/${questionId}/defer`, {
              fields: revision === undefined ? {} : { expected_project_version: revision },
              projectVersion: revision === undefined,
              continueWorkflow: true,
            })}/>}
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
        {(!snapshot.project.secondary_stopped || activeQuestion?.planning?.living_proposal_id) &&
          (activeQuestion?.phase === "secondary" || snapshot.workflow.next_action === "plan_secondary") &&
          <button className="quiet" disabled={busy} onClick={() => void write("/secondary/stop", { continueWorkflow: true })}>Stop follow-up questions</button>}
        {snapshot.workflow.next_action === "review_requirements" && scopePanel(snapshot)}
        {snapshot.workflow.next_action === "review_recommendations" && !!snapshot.workflow.recommendations?.length &&
          <Recommendations key={snapshot.workflow.project_version} version={snapshot.workflow.project_version}
            offers={snapshot.workflow.recommendations} busy={busy}
            save={choices => void write("/recommendations", { fields: { choices }, continueWorkflow: true })}/>}
        {briefReady && <div className="actions spread workspace-ready">
          <h1>{brief?.validation_status === "validated" && !brief.incomplete ? "Your brief is ready." : "Your draft is ready."}</h1>
          <button type="button" className="primary" aria-controls="brief-result" aria-expanded={briefOpen} onClick={() => void openBrief()}>
            {briefOpen ? "View brief" : "Get brief"} <Icon name="arrow" size={17}/>
          </button>
        </div>}
        {guest && brief && !briefReady && <div className="actions">
          <button type="button" className="quiet" disabled={busy} aria-controls="brief-result" aria-expanded={briefOpen}
            onClick={() => { setBriefOpen(true); setFocusBrief(true); }}>View saved draft</button>
        </div>}
      </>}
      </section>
      </div>
      {snapshot && brief && briefOpen && (!activeQuestion || guest) && <section id="brief-result" className="brief-result stack" aria-label="Generated brief">
        <Delivery brief={brief} busy={busy} pdf={preview?.versionId === brief.id ? preview.blob : null}
          exportBrief={exportBrief} previewPdf={() => void openBrief()} copy={copy}
          openScope={!activeQuestion && openItems.length ? { count: openItems.length, review: reviewOpenScope } : undefined}/>
        {!activeQuestion && <details ref={briefReview} className="card disclosure result-review"><summary>Review and edit brief</summary>{reviewPanels(snapshot)}</details>}
        {!activeQuestion && access && brief.history_available && <>
          <LivingBriefEditor key={`changes-${access.project_id}`} access={access} projectVersion={snapshot.workflow.project_version}
            requirements={snapshot.requirements} refreshWorkspace={refreshLivingBrief} compact/>
          <BriefHistory key={`history-${access.project_id}`} access={access} projectVersion={snapshot.workflow.project_version}/>
        </>}
      </section>}
    </main>
  </div>{upgraded && acknowledging && <div className="loading-overlay boutique-loading doubt-acknowledgement-overlay" role="status">
    <div className="loading-guide thinking-guide" aria-hidden="true">
      <img src={freelancerGuide} alt="" />
      <span className="thought-dots">!</span>
    </div>
    <strong className="card loading">We got your question.</strong>
  </div>}{showOverlayLoader && <div className={`loading-overlay boutique-loading${upgraded && integratedVoice ? " conversational-loading" : ""}`}>
    <div className={thinking ? "loading-guide thinking-guide" : "loading-guide"} aria-hidden="true">
      {thinking ? <>
        <img src={freelancerGuide} alt="" />
        <span className="thought-dots">…</span>
      </> : <div className="walking-guide"><img src={freelancerWalk} alt="" /></div>}
    </div>
    <strong className="card loading" role="status">{busyText}</strong>
    {!integratedVoice && access && reviewStage?.projectId === access.project_id &&
      <ReviewDoubtCard key={`${reviewStage.projectId}:${reviewStage.version}`} access={access} version={reviewStage.version} upgraded={upgraded}/>}
  </div>}</>;
}

const root = document.getElementById("root");
if (!root) throw new Error("Root element is missing");
const sharePath = /^\/share\/([^/]+)\/?$/.exec(location.pathname);
createRoot(root).render(<StrictMode>{sharePath
  ? <InviteGate>{(_, logout, signInCount) => <ShareView key={signInCount} id={sharePath[1]} logout={logout}/>}</InviteGate>
  : <PublicEntry workspace={(trial, leave) => <Workspace trial={trial} logout={leave}/>}/>
}</StrictMode>);
