import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { Access, Requirement } from "./api";
import { ApiError } from "./api";
import { Badge, Icon, label, Notice } from "./components";
import { useDictation } from "./dictation";
import { useSpeechMute } from "./audio";
import { useSpeechController } from "./speech-controller";
import { CapturedDetailsReview } from "./captured-details-review";
import { applyCapturedDetails } from "./captured-details";
import { changeKinds, livingBriefApi, proposalPageSize, requiresTarget } from "./living-brief-api";
import type { ChangeEdit, ChangeKind, ChangeProposal, ImpactPreview } from "./living-brief-api";

type EditRow = ChangeEdit & { key: string };
const maxChanges = 8;
const newRow = (target?: Requirement): EditRow => ({
  key: crypto.randomUUID(), kind: target ? "modify" : "add", text: "",
  requirement_id: target?.id ?? null, expected_requirement_version: target?.version ?? null,
});

function normalizedEdits(rows: EditRow[]): ChangeEdit[] {
  return rows.map(row => ({
    kind: row.kind,
    requirement_id: requiresTarget(row.kind) ? row.requirement_id : null,
    expected_requirement_version: requiresTarget(row.kind) ? row.expected_requirement_version : null,
    text: row.kind === "remove" ? null : (row.text ?? "").trim(),
  }));
}

export function LivingBriefEditor({ access, projectVersion, requirements, refreshWorkspace, compact = false }: {
  access: Access; projectVersion: number; requirements: Requirement[];
  refreshWorkspace: (continueWorkflow: boolean) => Promise<boolean>;
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [offset, setOffset] = useState(0);
  const [proposals, setProposals] = useState<ChangeProposal[] | null>(null);
  const [listError, setListError] = useState("");
  const [listAttempt, setListAttempt] = useState(0);
  const [proposal, setProposal] = useState<ChangeProposal | null>(null);
  const [request, setRequest] = useState("");
  const [clarification, setClarification] = useState("");
  const [rows, setRows] = useState<EditRow[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [previewChecked, setPreviewChecked] = useState(false);
  const operation = useRef(false);
  const createAttempt = useRef<{ raw: string; revision: number; key: string } | null>(null);
  const draftHeading = useRef<HTMLHeadingElement>(null);
  const focusDraft = useRef(false);
  const dictation = useDictation(setRequest, 6000);
  const targets = requirements.filter(item => !item.resolved_gap && !item.decision_coverage?.superseded);
  const targetsById = new Map(targets.map(item => [item.id, item]));
  const edits = normalizedEdits(rows);
  const saved = (proposal?.changes ?? []).map(({ edit }) => ({
    kind: edit.kind, requirement_id: edit.requirement_id,
    expected_requirement_version: edit.expected_requirement_version, text: edit.text,
  }));
  const dirty = JSON.stringify(edits) !== JSON.stringify(saved);
  const stale = Boolean(proposal?.state === "draft" && proposal.base_revision !== projectVersion);
  const valid = edits.every(edit => (edit.kind === "remove" || Boolean(edit.text)) &&
    (!requiresTarget(edit.kind) || Boolean(edit.requirement_id &&
      targetsById.get(edit.requirement_id)?.version === edit.expected_requirement_version)));
  const targetIds = edits.flatMap(edit => edit.requirement_id ? [edit.requirement_id] : []);
  const duplicateTargets = new Set(targetIds).size !== targetIds.length;
  const preview = proposal?.preview;
  const speech = useSpeechController();
  const muted = useSpeechMute();
  const followUp = preview?.analysis?.questions.join(" ") ?? "";
  const playNewClarification = useEffectEvent(() => {
    if (!compact || !open || stale || pending || muted || !speech.supported || !followUp || !proposal) return;
    speech.reportDisplayed(proposal.id, projectVersion, "living_brief_clarification", followUp);
    speech.speak({
      id: proposal.id,
      revision: projectVersion,
      origin: "living_brief_clarification",
      text: followUp,
      auto: true,
    });
  });
  useEffect(() => { playNewClarification(); }, [followUp, open, projectVersion, stale, pending, muted]);
  const canApply = proposal?.state === "draft" && preview?.status === "ready" && !!preview.preview_token
    && preview.base_revision === projectVersion && preview.proposal_version === proposal.version
    && !stale && !dirty && !conflict && valid && !duplicateTargets && previewChecked
    && (!preview.analysis || clarification.trim() === preview.analysis.clarification);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setProposals(null); setListError("");
    livingBriefApi(access).list(offset, controller.signal).then(
      result => { if (!controller.signal.aborted) setProposals(result); },
      cause => { if (!controller.signal.aborted) setListError(cause.message); },
    );
    return () => controller.abort();
  }, [access, listAttempt, offset, open]);

  useEffect(() => {
    if (proposal && focusDraft.current) {
      focusDraft.current = false;
      draftHeading.current?.focus();
    }
  }, [proposal]);

  async function perform(message: string, action: () => Promise<void>) {
    if (operation.current) return;
    operation.current = true;
    setPending(message); setError(""); setNotice("");
    try { await action(); }
    catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        setConflict(true); setConfirmed(false); setPreviewChecked(false);
      }
      setError(cause instanceof Error ? cause.message : "Could not complete the proposal action.");
    } finally {
      operation.current = false;
      setPending("");
    }
  }

  function selectDraft(next: ChangeProposal) {
    focusDraft.current = true;
    setProposal(next);
    setRows(next.changes.map(({ edit }) => ({ ...edit, key: crypto.randomUUID() })));
    setClarification(next.preview?.analysis?.clarification ?? "");
    setConfirmed(false); setConflict(false); setPreviewChecked(next.preview?.status === "ready");
  }

  function openDraft(id: string) {
    if (proposal?.state === "draft" && dirty && !window.confirm("Leave edits that have not been saved to this proposal?")) return;
    void perform("Opening proposal…", async () => selectDraft(await livingBriefApi(access).read(id)));
  }

  function refreshList() {
    setOffset(0);
    setListAttempt(value => value + 1);
  }

  function changeRows(next: EditRow[]) {
    setRows(next); setConfirmed(false); setPreviewChecked(false);
  }

  function createDraft(raw: string) {
    if (!raw.trim() || dictation.listening) return;
    void perform("Analysing your change…", async () => {
      const prior = createAttempt.current;
      const attempt = prior?.raw === raw && prior.revision === projectVersion
        ? prior : { raw, revision: projectVersion, key: crypto.randomUUID() };
      createAttempt.current = attempt;
      const next = await livingBriefApi(access).create(raw, projectVersion, attempt.key);
      createAttempt.current = null;
      setRequest("");
      dictation.clearRecognized();
      selectDraft(next);
      refreshList();
      const result = await livingBriefApi(access).preview(next, projectVersion, { clarification: "" });
      selectDraft({ ...next, preview: result });
    });
  }

  function analyseDraft() {
    if (!proposal || proposal.state !== "draft" || dirty) return;
    setConfirmed(false); setPreviewChecked(false);
    void perform("Analysing your change…", async () => {
      const api = livingBriefApi(access);
      const next = stale ? await api.save(proposal, projectVersion, edits) : proposal;
      const result = await api.preview(next, projectVersion, { clarification: clarification.trim() });
      selectDraft({ ...next, preview: result });
    });
  }

  function previewDraft() {
    if (!proposal || proposal.state !== "draft" || !valid || duplicateTargets) return;
    setConfirmed(false); setPreviewChecked(false);
    void perform("Preparing impact preview…", async () => {
      const api = livingBriefApi(access);
      const next = stale || dirty ? await api.save(proposal, projectVersion, edits) : proposal;
      setProposal(next);
      const result = await api.preview(next, projectVersion);
      setProposal({ ...next, preview: result });
      setConflict(false);
      setPreviewChecked(true);
      setNotice(result.status === "ready" ? "Impact preview is ready to review." :
        result.mapping_suggestions.length ? "Choose a suggested requirement or add a proposed change." :
          "Add a proposed change to continue.");
      if (next.version !== proposal.version) refreshList();
    });
  }

  function applyDraft() {
    if (!proposal || !preview || !canApply || !confirmed) return;
    void perform("Applying changes…", async () => {
      const receipt = await livingBriefApi(access).apply(proposal, preview);
      setProposal({ ...proposal, version: receipt.proposal_version, state: "applied", application: receipt });
      setConfirmed(false); setPreviewChecked(false); setConflict(false);
      refreshList();
      if (!await refreshWorkspace(true)) setNotice("Changes were applied. Refresh the project to continue.");
    });
  }

  function discardDraft() {
    if (!proposal || proposal.state !== "draft" || !window.confirm("Discard this proposal?")) return;
    void perform("Discarding proposal…", async () => {
      selectDraft(await livingBriefApi(access).discard(proposal));
      refreshList();
    });
  }

  function refresh() {
    void perform("Refreshing project…", async () => {
      if (await refreshWorkspace(false)) {
        setNotice("Project refreshed. Review the current requirements before previewing again.");
        setPreviewChecked(false);
        setConfirmed(false);
      } else {
        setError("Could not refresh the project. Your proposal remains available.");
      }
      refreshList();
    });
  }

  function updateRow(key: string, values: Partial<ChangeEdit>) {
    changeRows(rows.map(row => row.key === key ? { ...row, ...values } : row));
  }

  return <details className="disclosure stack compact" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Change the project brief</summary>
    {open && <div className="stack compact">
      <Notice message={error} error/>
      <Notice message={notice}/>
      {pending && <p role="status">{pending}</p>}
      {(conflict || stale) && <div className="stack compact">
        {stale && <p>The project changed after this proposal was saved. Review its targets and rebase the preview.</p>}
        <div className="actions">
            <button type="button" disabled={!!pending} onClick={refresh}>Refresh project</button>
          {conflict && proposal && <button type="button" disabled={!!pending} onClick={() => openDraft(proposal.id)}>Reload saved proposal</button>}
        </div>
      </div>}
      {!proposal && <form className="stack compact" onSubmit={event => {
        event.preventDefault();
        createDraft(dictation.recognized ? applyCapturedDetails(request, "", new FormData(event.currentTarget)) : request);
      }}>
        <label>What should change?
          <textarea value={request} onChange={event => setRequest(event.target.value)} maxLength={6000} required disabled={!!pending}/>
        </label>
        {dictation.interim && <p className="voice-interim preserve">{dictation.interim}</p>}
        {!!dictation.recognized && !dictation.listening && <CapturedDetailsReview text={request} disabled={!!pending}/>}
        <Notice message={dictation.message}/>
        <p className="muted small">Review dictated text before sending. Analysis uses the configured AI provider.</p>
        <div className="actions">
          {dictation.supported && <button type="button" disabled={!!pending} onClick={dictation.toggle} aria-pressed={dictation.listening}>
            <Icon name="mic" size={17}/>{dictation.listening ? "Stop recording" : "Speak the change"}
          </button>}
          <button type="submit" className="primary" disabled={!!pending || !request.trim() || dictation.listening}>Analyse change</button>
        </div>
      </form>}
      <details>
        <summary>Saved change proposals</summary>
        <Notice message={listError} error/>
        {listError && <button type="button" onClick={refreshList}>Retry proposals</button>}
        {!proposals && !listError && <p role="status">Loading proposals…</p>}
        {proposals?.length === 0 && <p className="muted">No proposals on this page.</p>}
        {proposals && <ul className="stack compact">{proposals.map(item => <li key={item.id} className="actions">
          <button type="button" disabled={!!pending} aria-pressed={proposal?.id === item.id}
            onClick={() => openDraft(item.id)}>{item.raw_request.slice(0, 90)}{item.raw_request.length > 90 && "…"}</button>
          <Badge value={item.state}/>
        </li>)}</ul>}
        <div className="actions">
          {offset > 0 && <button type="button" disabled={!!pending} onClick={() => setOffset(offset - proposalPageSize)}>Newer proposals</button>}
          {proposals?.length === proposalPageSize && <button type="button" disabled={!!pending}
            onClick={() => setOffset(offset + proposalPageSize)}>Older proposals</button>}
        </div>
      </details>
      {proposal && <section className="stack compact divided" aria-label="Selected change proposal">
        <div className="actions spread">
          <h2 ref={draftHeading} tabIndex={-1}>Change proposal</h2>
          <div className="actions">
            {proposal.state === "draft" && !dirty && <button type="button" disabled={!!pending} onClick={() => {
              setRequest(proposal.raw_request); setProposal(null); changeRows([]); setConflict(false); setNotice(""); setError("");
            }}>Revise request</button>}
            <button type="button" disabled={!!pending} onClick={() => {
              if (proposal.state === "draft" && dirty && !window.confirm("Leave edits that have not been saved to this proposal?")) return;
              setProposal(null); changeRows([]); setConflict(false); setNotice(""); setError("");
            }}>New proposal</button>
          </div>
        </div>
        <div className="stack compact"><h3>What you’re requesting</h3><p className="preserve">{proposal.raw_request}</p>
        </div>
        {proposal.state === "draft" && !!proposal.changes.length &&
          <div className="actions"><button type="button" disabled={!!pending || dirty}
            onClick={() => createDraft(proposal.raw_request)}>Analyse as a new proposal</button></div>}
        {proposal.application && <p role="status">Applied to project revision {proposal.application.applied_revision}.
          {" "}{proposal.application.question_ids.length === 1 ? "1 follow-up question was opened." :
            `${proposal.application.question_ids.length} follow-up questions were opened.`}</p>}
        {proposal.state === "discarded" && <p>This proposal was discarded.</p>}
        {proposal.state === "draft" && !proposal.changes.length &&
          (stale || conflict || preview?.status !== "ready" || preview.analysis?.status === "needs_clarification") &&
          <form className="stack compact" onSubmit={event => { event.preventDefault(); analyseDraft(); }}>
            {preview?.analysis?.status === "unavailable" && <p>Change analysis is temporarily unavailable. Your request is saved.</p>}
            {!!preview?.analysis?.questions.length && <div className="stack compact">
              <h3>What we need to clarify</h3>
              <ul>{preview.analysis.questions.map(question => <li key={question}>{question}</li>)}</ul>
              {compact && speech.supported && <button type="button" className="quiet" disabled={muted || !!pending}
                onClick={() => speech.speaking ? speech.stop() : proposal && speech.speak({
                  id: proposal.id, revision: projectVersion, origin: "living_brief_clarification", text: followUp,
                })}>
                {speech.speaking ? "Stop reading" : "Read clarification aloud"}</button>}
              <label>Your clarification<textarea maxLength={4000} value={clarification} disabled={!!pending}
                onChange={event => { setClarification(event.target.value); setConfirmed(false); }} /></label>
            </div>}
            <div className="actions"><button type="submit" className="primary" disabled={!!pending || dirty ||
              (!!preview?.analysis?.questions.length && (!clarification.trim() || clarification.trim() === preview.analysis.clarification))}>
              {preview?.analysis?.questions.length ? "Analyse with clarification" : "Analyse change"}
            </button></div>
          </form>}
        {!compact && proposal.state === "draft" && <details className="disclosure">
          <summary>Advanced change controls</summary>
          <form className="stack compact" onSubmit={event => { event.preventDefault(); previewDraft(); }}>
          {!rows.length && !!preview?.direct_changes.length &&
            <button type="button" onClick={() => changeRows(preview.direct_changes.map(({ edit }) =>
              ({ ...edit, key: crypto.randomUUID() })))}>Edit the proposed changes manually</button>}
          {preview?.status === "needs_mapping" && (preview.mapping_suggestions.length > 0 || preview.suggested_workflows.length > 0) &&
            <div className="stack compact">
              {preview.suggested_workflows.length > 0 && <p>Possible workflows: {preview.suggested_workflows.map(label).join(", ")}</p>}
              {preview.mapping_suggestions.map(item => {
                const current = targetsById.get(item.requirement_id);
                return <button key={item.requirement_id} type="button"
                  disabled={!current || !!pending || rows.length >= maxChanges || targetIds.includes(item.requirement_id)}
                  onClick={() => changeRows([...rows, newRow(current)])}>Use requirement: {item.text}</button>;
              })}
            </div>}
          {rows.map((row, index) => {
            const target = row.requirement_id ? targetsById.get(row.requirement_id) : undefined;
            const changedTarget = target && row.expected_requirement_version !== target.version;
            return <fieldset key={row.key} className="card item-card compact" disabled={!!pending}>
              <legend>Proposed change {index + 1}</legend>
              <label>Change type<select value={row.kind} onChange={event => {
                const kind = event.target.value as ChangeKind;
                updateRow(row.key, { kind, ...(!requiresTarget(kind) ? { requirement_id: null, expected_requirement_version: null } : {}) });
              }}>{Object.entries(changeKinds).map(([key, value]) => <option key={key} value={key}>{value}</option>)}</select></label>
              {requiresTarget(row.kind) && <label>Requirement to change<select required value={row.requirement_id ?? ""}
                onChange={event => {
                  const choice = targetsById.get(event.target.value);
                  updateRow(row.key, { requirement_id: choice?.id ?? null, expected_requirement_version: choice?.version ?? null });
                }}>
                <option value="">Choose a requirement</option>
                {row.requirement_id && !target && <option value={row.requirement_id}>Previous target is unavailable</option>}
                {targets.map(item => <option key={item.id} value={item.id}>{item.text}</option>)}
              </select></label>}
              {changedTarget && <div className="stack compact">
                <p>The selected requirement was edited. The current wording is “{target.text}”</p>
                <button type="button" onClick={() => updateRow(row.key, { expected_requirement_version: target.version })}>Use current requirement version</button>
              </div>}
              {row.kind !== "remove" && <label>Proposed wording<textarea value={row.text ?? ""} maxLength={2000} required
                onChange={event => updateRow(row.key, { text: event.target.value })}/></label>}
              <div className="actions"><button type="button" onClick={() => changeRows(rows.filter(item => item.key !== row.key))}>Remove proposed change</button></div>
            </fieldset>;
          })}
          {duplicateTargets && <p role="status">Choose each requirement only once in this proposal.</p>}
          <div className="actions">
            <button type="button" disabled={!!pending || rows.length >= maxChanges} onClick={() => changeRows([...rows, newRow()])}>Add proposed change</button>
            <button type="submit" disabled={!!pending || !valid || duplicateTargets} aria-describedby="impact-provider-disclosure">
              {stale ? "Rebase and preview" : "Preview manual changes"}
            </button>
            <button type="button" disabled={!!pending} onClick={discardDraft}>Discard proposal</button>
          </div>
          <p id="impact-provider-disclosure" className="small muted">If symbolic review is enabled, the preview sends relevant proposed wording to the configured AI provider.</p>
        </form></details>}
        {!!preview?.direct_changes.length && <ImpactComparison preview={preview} targets={targetsById} technical={!compact}
          applied={proposal.state === "applied"} outdated={proposal.state === "draft" && (stale || dirty || conflict)}/>}
        {proposal.state === "draft" && preview?.status === "ready" && <div className="stack compact">
          <label className="checkline"><input type="checkbox" checked={confirmed && !!canApply} disabled={!canApply || !!pending}
            onChange={event => setConfirmed(event.target.checked)}/>I reviewed this preview and approve the proposed changes.</label>
          <div className="actions"><button type="button" className="primary" disabled={!canApply || !confirmed || !!pending}
            onClick={applyDraft}>Apply reviewed changes</button></div>
          {!previewChecked && !stale && !dirty && !conflict && <p className="muted small">Preview the saved changes before applying.</p>}
        </div>}
      </section>}
    </div>}
  </details>;
}

function ImpactComparison({ preview, targets, applied, outdated, technical }: {
  preview: ImpactPreview; targets: Map<string, Requirement>; applied: boolean; outdated: boolean; technical: boolean;
}) {
  const items = (values: string[]) => values.map(value => label(value.split(":").at(-1) ?? value)).join(", ");
  const additions = preview.direct_changes.filter(change => change.prior === null);
  const replacements = preview.direct_changes.filter(change => change.prior !== null);
  return <section className="stack compact divided" aria-label={applied ? "Applied change comparison" : "Impact preview"}>
    <h3>{applied ? "Applied change comparison" : "Impact preview"}</h3>
    {outdated && <p>This comparison uses the earlier draft. Preview your changes again before applying.</p>}
    {!!additions.length && <div className="stack compact">
      <h4>New functionality</h4>
      <ul>{additions.map(change => <li key={change.result_requirement_id}>{change.edit.text}</li>)}</ul>
    </div>}
    {!!replacements.length && <h4>Existing requirements that would change</h4>}
    {replacements.map(change => <div key={change.result_requirement_id} className="stack compact">
      <dl className="impact-comparison">
        <div><dt>Before</dt><dd className="preserve">{change.prior?.text ?? "No previous requirement"}</dd></div>
        <div><dt>{applied ? "Applied" : "Proposed"}</dt><dd className="preserve">{change.edit.text ?? "Remove from scope"}</dd></div>
      </dl>
    </div>)}
    <h4>Business workflows affected</h4>
    {!!preview.affected_workflows.length && <ul>{preview.affected_workflows.map(workflow =>
      <li key={workflow}>{label(workflow)}{preview.introduced_workflows.includes(workflow) ? " (new)" :
        preview.removed_workflows.includes(workflow) ? " (removed)" : ""}</li>)}</ul>}
    {!preview.affected_workflows.length && <p>No workflow was linked to these edits in this preview.</p>}
    {!!preview.affected_workflows.length && !preview.grounded_rule_count &&
      <p className="muted small">These are dependency links. No new workflow rule was verified for these edits.</p>}
    {!!preview.unmapped_change_indexes.length && <p>Some changes could still have effects outside the workflows shown.</p>}
    {!!preview.removed_capabilities.length && <p>Scope removed from the project: {items(preview.removed_capabilities)}</p>}
    {preview.affected_requirements.length > 0 && <details>
      <summary>Other affected requirements ({preview.affected_requirements.length})</summary>
      <ul>{preview.affected_requirements.map(item => <li key={item.requirement_id}>{item.text}</li>)}</ul>
    </details>}
    {preview.unaffected_requirement_ids.length > 0 && <details>
      <summary>Unaffected requirements ({preview.unaffected_requirement_ids.length})</summary>
      <ul>{preview.unaffected_requirement_ids.map(id => <li key={id}>{targets.get(id)?.text ?? "Earlier requirement"}</li>)}</ul>
    </details>}
    {preview.consistency?.status === "unsat" && <p role="alert">The workflow checks found a policy conflict. Review the wording and affected requirements.</p>}
    {preview.consistency?.status === "unknown" && <p>We could not complete the rule consistency check for these changes.</p>}
    {preview.new_findings.length > 0 && <details>
      <summary>Questions this change may raise ({preview.new_findings.length})</summary>
      <ul>{preview.new_findings.map(item => <li key={item.decision_id}>{item.critical && <strong>Critical · </strong>}{item.question}</li>)}</ul>
    </details>}
    {technical && <details>
      <summary>Analysis details</summary>
      {preview.reconsider_decisions.length > 0 && <p>Policies to reconsider: {items(preview.reconsider_decisions)}</p>}
      {preview.introduced_capabilities.length > 0 && <p>Added capabilities: {items(preview.introduced_capabilities)}</p>}
      <p>{preview.grounded_rule_count ?? 0} evidence-grounded workflow rules for the proposed changes.</p>
      {preview.symbolic_coverage !== "not_run" && <p>Simulation coverage {label(preview.symbolic_coverage)} ·
        {" "}{preview.scenarios_rerun} scenarios rerun · {preview.reused_workflows} workflows reused</p>}
      {preview.compiler_status && <p>Compiler status {label(preview.compiler_status)}</p>}
      <ul>{preview.dependency_impacts.filter(item => item.path.length > 1).map(item => <li key={item.key}>
        {item.path.map(key => items([key])).join(" → ")}
      </li>)}</ul>
    </details>}
  </section>;
}
