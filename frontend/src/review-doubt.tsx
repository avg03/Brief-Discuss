import { useEffect, useRef, useState } from "react";
import { ApiError, projectApi } from "./api";
import type { Access } from "./api";
import { Icon, Notice } from "./components";
import { useDictation } from "./dictation";
import { useSpeechController } from "./speech-controller";
import { voiceSessionId } from "./audio";

export type ReviewDoubt = { id: string; project_version: number; prompt: string };

export function useInGapDoubt(
  access: Access | null,
  stage: { projectId: string; version: number } | null,
  paused: boolean,
  upgraded: boolean,
) {
  const [doubt, setDoubt] = useState<ReviewDoubt | null>(null);
  const startedRef = useRef<string | undefined>(undefined);
  const path = access ? `/conversation/${voiceSessionId(access.project_id)}/review-doubt` : "";

  useEffect(() => {
    if (!access || !stage || !path || paused) return;
    if (doubt && doubt.project_version === stage.version) return;

    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void projectApi(access)<ReviewDoubt | null>(path, {
        method: "POST",
        signal: controller.signal,
        body: { expected_project_version: stage.version },
      }).then(async question => {
        if (controller.signal.aborted || !question || question.project_version !== stage.version) return;
        if (upgraded) {
          await projectApi(access)(`${path}/${question.id}/show`, {
            method: "POST",
            signal: controller.signal,
            body: { expected_project_version: stage.version },
          });
        }
        if (!controller.signal.aborted) {
          startedRef.current = undefined;
          setDoubt(question);
        }
      }).catch(() => { /* Processing continues if no optional clarification is pending. */ });
    }, 1200);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [access, path, stage, paused, upgraded, doubt]);

  async function notifyStart(current: ReviewDoubt) {
    if (!access || !path || !upgraded || startedRef.current === current.id) return true;
    startedRef.current = current.id;
    try {
      await projectApi(access)(`${path}/${current.id}/start`, {
        method: "POST",
        body: { expected_project_version: current.project_version },
      });
      return true;
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        setDoubt(null);
      } else {
        startedRef.current = undefined;
      }
      return false;
    }
  }

  async function submit(current: ReviewDoubt, rawText: string, recognizedText: string) {
    if (!access || !path) return false;
    const ok = await notifyStart(current);
    if (!ok) return false;
    try {
      await projectApi(access)(`${path}/${current.id}/answer`, {
        method: "POST",
        body: {
          expected_project_version: current.project_version,
          raw_text: rawText.trim(),
          recognized_text: recognizedText || null,
        },
      });
      setDoubt(null);
      return true;
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        setDoubt(null);
        return true;
      }
      throw cause;
    }
  }

  async function skip(current: ReviewDoubt) {
    if (!access || !path) return;
    if (!upgraded) {
      setDoubt(null);
      return;
    }
    try {
      await projectApi(access)(`${path}/${current.id}/skip`, {
        method: "POST",
        body: { expected_project_version: current.project_version },
      });
    } catch (cause) {
      if (!(cause instanceof ApiError && cause.status === 409)) throw cause;
    } finally {
      setDoubt(null);
    }
  }

  return {
    doubt,
    clear: () => setDoubt(null),
    notifyStart,
    submit,
    skip,
  };
}

export function ReviewDoubtCard({ access, version, upgraded }: { access: Access; version: number; upgraded: boolean }) {
  const [doubt, setDoubt] = useState<ReviewDoubt | null>(null);
  const [answer, setAnswer] = useState("");
  const [dismissed, setDismissed] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const started = useRef<Promise<boolean>>(undefined);
  const speech = useSpeechController();
  const voice = useDictation(setAnswer, 3000, true);
  const path = `/conversation/${voiceSessionId(access.project_id)}/review-doubt`;

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void projectApi(access)<ReviewDoubt | null>(path, { method: "POST", signal: controller.signal,
        body: { expected_project_version: version } }).then(async question => {
        if (controller.signal.aborted || question?.project_version !== version) return;
        if (upgraded) await projectApi(access)(`${path}/${question.id}/show`, {
          method: "POST", signal: controller.signal, body: { expected_project_version: version },
        });
        if (!controller.signal.aborted) {
          setDoubt(question);
          speech.reportDisplayed(question.id, question.project_version, "in_gap_clarification", question.prompt);
          speech.speak({
            id: question.id,
            revision: question.project_version,
            origin: "in_gap_clarification",
            text: question.prompt,
            auto: true,
          });
        }
      }).catch(() => { /* Primary review continues when an optional question is unavailable. */ });
    }, 1500);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [access, path, version, upgraded, speech]);

  if (!doubt || dismissed) return null;
  if (saved) return <p className="card review-gap" role="status">Answer saved. BriefReady will include it in the review.</p>;

  async function updateReply(question: ReviewDoubt, action: "start" | "skip") {
    try {
      await projectApi(access)(`${path}/${question.id}/${action}`, {
        method: "POST", body: { expected_project_version: question.project_version },
      });
      return true;
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) setDismissed(true);
      else setError(cause instanceof Error ? cause.message : "Could not update this follow-up.");
      return false;
    }
  }

  function startReply(question: ReviewDoubt) {
    if (!upgraded) return Promise.resolve(true);
    started.current ??= updateReply(question, "start").then(ok => {
      if (!ok) started.current = undefined;
      return ok;
    });
    return started.current;
  }

  async function submit(question: ReviewDoubt) {
    if (!answer.trim() || saving || voice.listening) return;
    speech.stop();
    setSaving(true); setError("");
    try {
      if (!(await startReply(question))) return;
      await projectApi(access)(`${path}/${question.id}/answer`, {
        method: "POST", body: { expected_project_version: question.project_version, raw_text: answer.trim(),
          recognized_text: voice.recognized || null },
      });
      setAnswer(""); voice.clearRecognized(); setSaved(true);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) setDismissed(true);
      else setError(cause instanceof Error ? cause.message : "Could not save this answer.");
    } finally { setSaving(false); }
  }

  const activeHere = speech.activeRequest?.id === doubt.id;
  return <form className="card review-gap stack compact" onSubmit={event => {
    event.preventDefault();
    void submit(doubt);
  }}>
    <div className="actions spread">
      <h2>{doubt.prompt}</h2>
      <span className="muted small">Quick clarification</span>
    </div>
    <label>Your answer<textarea rows={2} maxLength={3000} value={answer} required readOnly={voice.listening}
      disabled={saving} onChange={event => {
        setAnswer(event.target.value);
        if (event.target.value.trim()) void startReply(doubt);
      }}/></label>
    {voice.interim && <p className="voice-interim preserve">{voice.interim}</p>}
    <Notice message={error} error/><Notice message={voice.message}/><Notice message={speech.message}/>
    <div className="actions">
      {voice.supported && <button type="button" disabled={saving} onClick={() => {
        if (voice.listening) voice.toggle();
        else void startReply(doubt).then(ok => { if (ok) voice.toggle(); });
      }} aria-pressed={voice.listening}>
        <Icon name="mic" size={17}/>{voice.listening ? "Finish speaking" : "Speak your reply"}</button>}
      <button className="primary" disabled={saving || voice.listening || !answer.trim()}>{saving ? "Saving…" : "Send answer"}</button>
      <button className="quiet" type="button" disabled={saving} onClick={() => {
        speech.stop();
        if (!upgraded) { setDismissed(true); return; }
        void updateReply(doubt, "skip").then(ok => { if (ok) setDismissed(true); });
      }}>Skip</button>
      {upgraded && speech.supported && <button type="button" className="quiet" disabled={voice.listening || saving}
        onClick={() => speech.speaking && activeHere ? speech.stop() : speech.speak({
          id: doubt.id, revision: doubt.project_version, origin: "in_gap_clarification", text: doubt.prompt,
        })}>
        {speech.speaking && activeHere ? "Stop reading" : "Read question aloud"}</button>}
    </div>
  </form>;
}
