import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import type { Question, Requirement, Status } from "./api";
import { useDictation } from "./dictation";

export type IconName = "file" | "inbox" | "scope" | "chat" | "review" | "send" | "arrow" | "mic" | "spark" | "lock" | "check" | "folder" | "chevron";
const paths: Record<IconName, ReactNode> = {
  file: <><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6M8 13h8m-8 4h6"/></>,
  inbox: <><path d="M4 4h16l2 10v5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-5z"/><path d="M2 14h6l2 3h4l2-3h6"/></>,
  scope: <><path d="M9 6h11M9 12h11M9 18h11M4 6h1m-1 6h1m-1 6h1"/></>,
  chat: <path d="M20 17H9l-5 4V6a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2Z"/>,
  review: <><circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5m-13-11 2 2 3-4"/></>,
  send: <path d="m22 2-7 20-4-9-9-4Zm0 0L11 13"/>,
  arrow: <path d="M4 12h15m-6-6 6 6-6 6"/>,
  mic: <><rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2m-7 9v3"/></>,
  spark: <path d="m12 2 2.8 7.2L22 12l-7.2 2.8L12 22l-2.8-7.2L2 12l7.2-2.8Z"/>,
  lock: <><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4m-4 4v2"/></>,
  check: <path d="m5 12 4 4L19 6"/>,
  folder: <path d="M3 5h6l2 2h10v13H3z"/>,
  chevron: <path d="m6 9 6 6 6-6"/>,
};
export function Icon({ name, size = 19 }: { name: IconName; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">{paths[name]}</svg>;
}
export function Notice({ message, error = false }: { message: string; error?: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { if (error && message) ref.current?.focus(); }, [error, message]);
  return message ? <div ref={ref} tabIndex={-1} className={error ? "notice error" : "notice"} role={error ? "alert" : "status"}>{message}</div> : null;
}
export const label = (value: string) => value.replaceAll("_", " ");
export function Badge({ value }: { value: string }) { return <span className={`badge ${value}`}>{label(value)}</span>; }
function plain(text: string) {
  return text.replace(/\\([\\`*_{}\[\]()#+\-.!|])/g, "$1").replace(/&(amp|lt|gt);/g, (_, entity: string) => ({ amp: "&", lt: "<", gt: ">" }[entity] ?? ""));
}
export function briefText(markdown: string): string {
  return markdown.split(/\r?\n/).map(line => plain(line.replace(/^#{1,6}\s+/, ""))).join("\n");
}

export function BriefContent({ markdown }: { markdown: string }) {
  let beforeSections = true;
  let currentSection = "";
  const groups = markdown.split(/\r?\n/).reduce<{ kind: string; lines: string[]; labels?: string[] }[]>((result, raw) => {
    const line = raw.trim();
    if (!line) return result;
    const heading = /^#{1,6}\s+/.exec(line);
    if (heading) {
      const kind = heading[0].trim() === "#" ? "title" : heading[0].trim() === "##" ? "heading" : "subheading";
      if (kind !== "title") beforeSections = false;
      if (kind === "heading") currentSection = plain(line.slice(heading[0].length));
      result.push({ kind, lines: [plain(line.slice(heading[0].length))] });
    }
    else if ((beforeSections && /^(Client|Contact|Prepared for|Date): /.test(line)) ||
      (currentSection === "Project Contacts" && line.includes(": ") && !line.startsWith("- "))) {
      const split = line.indexOf(": ");
      const label = plain(line.slice(0, split));
      const value = plain(line.slice(split + 2));
      const last = result.at(-1);
      if (last?.kind === "meta") { last.labels!.push(label); last.lines.push(value); }
      else result.push({ kind: "meta", labels: [label], lines: [value] });
    }
    else if (/^[-*]\s+/.test(line)) {
      const item = plain(line.slice(2));
      const last = result.at(-1);
      if (last?.kind === "list") last.lines.push(item);
      else result.push({ kind: "list", lines: [item] });
    } else result.push({ kind: result.at(-1)?.kind === "title" ? "subtitle" : "paragraph", lines: [plain(line)] });
    return result;
  }, []);
  return <article className="brief-content"><div className="brief-masthead"><span>BRIEFREADY</span><span>PROJECT SPECIFICATION</span></div>{groups.map(({ kind, lines, labels }, index) =>
    kind === "title" ? <h3 className="brief-document-title" key={index}>{lines[0]}</h3> :
      kind === "subtitle" ? <p className="brief-document-subtitle" key={index}>{lines[0]}</p> :
      kind === "heading" ? <h4 className="brief-document-section" key={index}>{lines[0]}</h4> :
      kind === "subheading" ? <h5 className="brief-document-subheading" key={index}>{lines[0]}</h5> :
      kind === "meta" ? <dl className="brief-client-details" key={index}>{lines.map((value, i) => <div key={i}><dt>{labels![i]}</dt><dd>{value}</dd></div>)}</dl> :
      kind === "list" ? <ul key={index}>{lines.map((line, i) => <li key={i}>{line}</li>)}</ul> :
        <p className={index === groups.length - 1 ? "brief-document-note" : undefined} key={index}>{lines[0]}</p>)}</article>;
}

export function RequirementCard({ item, source, save, busy }: {
  item: Requirement; source: string; save: (text: string, status: Status) => Promise<boolean>; busy: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(item.text);
  const [status, setStatus] = useState<Status>(item.status);
  const [confirmed, setConfirmed] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (await save(text.trim(), status)) setEditing(false);
  };
  return <article className="card item-card">
    <Badge value={item.decision_coverage?.review_pending ? "Evidence review pending" : item.status}/><h3>{item.text}</h3>
    {item.evidence.map((evidence, index) => {
      const chars = Array.from(source);
      const original = evidence.source_id && chars.slice(evidence.start, evidence.end).join("") === evidence.quote;
      return <details key={index}><summary>{evidence.answer_id ? "Answer evidence" : original ? "Match in original request" : "Client statement evidence"}</summary>
        <blockquote>{original && chars.slice(Math.max(0, evidence.start - 70), evidence.start).join("")}<mark>{evidence.quote}</mark>{original && chars.slice(evidence.end, evidence.end + 70).join("")}</blockquote>
      </details>;
    })}
    {editing ? <form className="stack compact" onSubmit={submit}>
      <label>Requirement<textarea value={text} maxLength={5000} onChange={event => setText(event.target.value)} required /></label>
      <label>Status<select value={status} onChange={event => { setStatus(event.target.value as Status); setConfirmed(false); }}>
        <option value="confirmed">Confirmed</option><option value="unclear">Unclear</option><option value="missing">Missing</option>
      </select></label>
      {status === "confirmed" && <label className="checkline"><input required type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)}/>I confirm this wording as a client statement.</label>}
      <div className="actions"><button className="primary" disabled={busy || !text.trim()}>Save requirement</button><button type="button" onClick={() => setEditing(false)}>Cancel</button></div>
    </form> : <button className="quiet" disabled={busy} onClick={() => { setText(item.text); setStatus(item.status); setConfirmed(false); setEditing(true); }}>Edit requirement</button>}
  </article>;
}

const examples: Record<string, string[]> = {
  site_structure: ["Home", "Services", "Contact"],
  content_responsibility: ["You supply it", "Freelancer creates it", "Shared work"],
  ordering_methods: ["Browse products", "Choose how to order", "Confirm the order"],
};
export function QuestionCard({ item, index, total, save, defer, busy, review }: {
  item: Question; index: number; total: number; save: (value: string, key: string) => Promise<boolean>; defer: () => void; busy: boolean; review?: () => void;
}) {
  const [answer, setAnswer] = useState("");
  const [other, setOther] = useState("");
  const retry = useRef<{ answer: string; key: string } | null>(null);
  const value = (answer === "__other" ? other : answer).trim();
  const form = item.form;
  const maxLength = form.kind === "short_text" ? 500 : 30000;
  const voice = useDictation(setAnswer, maxLength);
  const visual = form.visual_key ? examples[form.visual_key] : undefined;
  return <form className="card item-card stack elevated" onSubmit={event => {
    event.preventDefault();
    if (busy || voice.listening || !value) return;
    if (retry.current?.answer !== value) retry.current = { answer: value, key: crypto.randomUUID() };
    void save(value, retry.current.key);
  }}>
    <p className="small muted">Question {index + 1}{item.phase === "secondary" ? ` of ${total} · Freelancer follow-up` : " · Project requirements"}</p>
    <fieldset disabled={busy} aria-describedby={form.help_text ? `help-${item.id}` : undefined}>
      <legend id={`question-${item.id}`} tabIndex={-1}>{item.prompt}</legend>
      {form.kind === "single_choice" ? <div className="choices">
        {[...form.options, ...(form.allow_other ? ["__other"] : [])].map(option =>
          <label className="choice" key={option}><input type="radio" name={item.id} value={option} checked={answer === option} onChange={() => setAnswer(option)} required />{option === "__other" ? "Other" : option}</label>)}
        {answer === "__other" && <label>Your option<input required value={other} onChange={event => setOther(event.target.value)} maxLength={500} /></label>}
      </div> : <div className="stack compact">
        <label>Your answer{form.kind === "short_text" ?
          <input value={answer} onChange={event => setAnswer(event.target.value)} required maxLength={maxLength} /> :
          <textarea value={answer} onChange={event => setAnswer(event.target.value)} required maxLength={maxLength} />}</label>
        <div className="actions"><button type="button" onClick={voice.toggle} aria-pressed={voice.listening}>
          <Icon name="mic" size={17}/>{voice.listening ? "Stop recording" : "Dictate answer"}
        </button>{voice.listening && <span role="status" className="badge confirmed">Listening…</span>}</div>
        <Notice message={voice.message}/>
      </div>}
      {(visual || form.help_text) && <details className="disclosure"><summary>Help me decide</summary>
        {form.help_text && <p id={`help-${item.id}`} className="muted">{form.help_text}</p>}
        {visual && <div className="visual" aria-label="Illustrative options">{visual.map((step, i) => <span key={step}><small>{i + 1}</small>{step}</span>)}</div>}
      </details>}
    </fieldset>
    <div className="actions spread divided"><div className="actions"><button className="primary" disabled={busy || voice.listening || !value}>Save answer</button><button type="button" disabled={busy || voice.listening} onClick={defer}>Not sure / decide later</button></div>
      {review && <button className="quiet" type="button" disabled={busy} onClick={review}>Review draft <Icon name="chevron" size={16}/></button>}
    </div>
  </form>;
}
