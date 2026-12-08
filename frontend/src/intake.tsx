import { useState } from "react";
import { Icon, Notice } from "./components";
import type { Access } from "./api";
import { useDictation } from "./dictation";

const example = "I need a modern clothing store website where customers can browse our collection and place orders online. We will supply the product photos and descriptions.";

export function Intake({ busy, create, open }: { busy: boolean; create: (source: string) => void; open: (access: Access) => void }) {
  const [source, setSource] = useState("");
  const [project, setProject] = useState("");
  const [token, setToken] = useState("");
  const [fileMessage, setFileMessage] = useState("");
  const { listening, message: voiceMessage, supported, toggle } = useDictation(setSource, 30000);
  return <div className="stack">
      <form className="card intake-card stack elevated" onSubmit={event => { event.preventDefault(); if (!busy && !listening && source.trim()) create(source); }}>
        <div className="actions spread"><label htmlFor="source">Project description</label>{listening && <span role="status" className="badge confirmed">Listening…</span>}</div>
        <div className="stack compact">
          <textarea id="source" aria-describedby="source-hint" rows={4} placeholder="I need an online store for my clothing brand." value={source} onChange={event => setSource(event.target.value)} maxLength={30000} required disabled={busy}/>
          <div className="actions spread"><p id="source-hint" className="muted small">Include who it’s for and what it needs to do.</p><button type="button" className="quiet" disabled={busy || listening} onClick={() => setSource(example)}>Use example</button></div>
        </div>
        <Notice message={voiceMessage}/>
        <p id="intake-ai-disclosure" className="muted small">Starting a brief sends your description and relevant answers to the configured AI provider.</p>
        <div className="actions spread divided">
          <button type="button" disabled={busy} onClick={toggle} aria-pressed={listening}><Icon name="mic" size={18}/>{listening ? "Stop recording" : "Dictate"}</button>
          <button className="primary" aria-describedby="intake-ai-disclosure" disabled={busy || !source.trim() || listening}>Start brief <Icon name="arrow" size={18}/></button>
        </div>
        {supported && <p className="muted small">Your browser may send audio to its speech service. You can edit the transcript before starting.</p>}
      </form>
      <details id="open-project" className="card access-card"><summary><Icon name="folder" size={17}/> Reopen a project</summary>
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
      </details>
  </div>;
}
