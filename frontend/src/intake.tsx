import { useRef, useState } from "react";
import { stopAudio } from "./audio";
import { Icon, Notice } from "./components";
import type { Access } from "./api";
import { useDictation } from "./dictation";
import { VoiceStage } from "./voice-stage";
import { CapturedDetailsReview } from "./captured-details-review";
import { applyCapturedDetails } from "./captured-details";

const example = "I need a modern clothing store website where customers can browse our collection and place orders online. We will supply the product photos and descriptions.";

export function Intake({ busy, create, open, voiceFirst = false, submissionDisabled = false }: {
  busy: boolean; create: (source: string, recognized?: string) => void; open?: (access: Access) => void; voiceFirst?: boolean; submissionDisabled?: boolean;
}) {
  const [source, setSource] = useState("");
  const [typing, setTyping] = useState(false);
  const [project, setProject] = useState("");
  const [token, setToken] = useState("");
  const [fileMessage, setFileMessage] = useState("");
  const input = useRef<HTMLTextAreaElement>(null);
  const intakeForm = useRef<HTMLFormElement>(null);
  const { listening, message: voiceMessage, supported, toggle, interim, level, recognized, clearRecognized } =
    useDictation(setSource, 30000, voiceFirst);
  const showInput = !voiceFirst || typing;

  function clearAndSpeakAgain() {
    setSource("");
    clearRecognized();
    setTyping(false);
    toggle();
    requestAnimationFrame(() => intakeForm.current?.querySelector<HTMLButtonElement>(".voice-mic")?.focus());
  }

  function openEditor() {
    setTyping(true);
    requestAnimationFrame(() => input.current?.focus());
  }

  function typeInstead() {
    if (listening) stopAudio();
    setSource("");
    clearRecognized();
    openEditor();
  }

  return <div className="stack">
      <form ref={intakeForm} className="card intake-card stack elevated" onSubmit={event => {
        event.preventDefault();
        if (!busy && !submissionDisabled && !listening && source.trim()) {
          const reviewed = recognized ? applyCapturedDetails(source, "", new FormData(event.currentTarget)) : source;
          create(reviewed, recognized || undefined);
        }
      }}>
        {voiceFirst && <VoiceStage state={listening ? "listening" : recognized ? "review" : "ready"}
          level={level} supported={supported} disabled={busy} toggle={toggle} typeInstead={typeInstead}/>}
        {showInput && <div className="actions spread"><label htmlFor="source">Project description</label>{listening && !voiceFirst && <span role="status" className="badge confirmed">Listening…</span>}</div>}
        <div className="stack compact">
          {showInput ? <textarea ref={input} id="source" aria-describedby="source-hint" rows={4} placeholder="I need an online store for my clothing brand." value={source} onChange={event => setSource(event.target.value)} maxLength={30000} required disabled={busy}/>
            : (source || interim) && <div className="stack compact">
              <p className="small muted">Transcript</p>
              <p className="preserve voice-transcript" aria-live="polite">{source}</p>
            </div>}
          {interim && <p className="voice-interim preserve">{interim}</p>}
          <div className="actions spread"><p id="source-hint" className="muted small">{recognized
            ? "Check the budget, percentages, deadlines and payment details in your transcript."
            : "Include who it’s for and what it needs to do."}</p>
            <div className="actions">
              {voiceFirst && !showInput && source.trim() &&
                <button type="button" className="quiet" disabled={busy || listening} onClick={openEditor}>Edit text</button>}
              {voiceFirst && supported && source.trim() &&
                <button type="button" className="quiet" disabled={busy || listening} onClick={clearAndSpeakAgain}>Clear and speak again</button>}
              <button type="button" className="quiet" disabled={busy || listening} onClick={() => {
                clearRecognized();
                setSource(example);
              }}>Use example</button>
            </div>
          </div>
        </div>
        {recognized && !listening && <CapturedDetailsReview text={source} disabled={busy}/>}
        <Notice message={voiceMessage}/>
        <p id="intake-ai-disclosure" className="muted small">Your description, answers, and submitted transcripts may be checked by Microsoft Foundry for unsafe instructions. Accepted content is used to prepare your brief.</p>
        <div className="actions spread divided">
          {!voiceFirst && <button type="button" disabled={busy} onClick={toggle} aria-pressed={listening}><Icon name="mic" size={18}/>{listening ? "Stop recording" : "Dictate"}</button>}
          <button className="primary" aria-describedby="intake-ai-disclosure" disabled={busy || submissionDisabled || !source.trim() || listening}>Start brief <Icon name="arrow" size={18}/></button>
        </div>
        {supported && <p className="muted small">Your browser may send audio to its speech service.{voiceFirst
          ? " Choose Edit text to revise your transcript or Type instead to start a blank draft."
          : " You can edit the transcript before starting."}</p>}
      </form>
      {open && <details id="open-project" className="card access-card"><summary><Icon name="folder" size={17}/> Reopen a project</summary>
        <form className="stack compact" onSubmit={event => { event.preventDefault(); open({ project_id: project.trim(), owner_token: token.trim() }); }}>
          <label>Load owner access file<input type="file" accept=".json,application/json" disabled={busy} onChange={async event => {
            const file = event.currentTarget.files?.[0];
            if (!file) return;
            try {
              if (file.size > 4096) throw new Error();
              const value = JSON.parse(await file.text()) as Partial<Access> | null;
              if (typeof value?.project_id !== "string" || typeof value.owner_token !== "string" || !value.project_id || !value.owner_token) throw new Error();
              setProject(value.project_id); setToken(value.owner_token); setFileMessage("");
            } catch {
              setFileMessage("Choose the BriefReady owner access JSON file or paste your details below.");
            }
          }}/></label>
          <Notice message={fileMessage} error />
          <label>Project ID<input value={project} onChange={event => setProject(event.target.value)} required /></label>
          <label>Owner token<input type="password" autoComplete="off" value={token} onChange={event => setToken(event.target.value)} required /></label>
          <button disabled={busy}>Open workspace</button>
        </form>
      </details>}
  </div>;
}
