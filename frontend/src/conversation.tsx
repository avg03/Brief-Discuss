import { useCallback, useContext, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { ApiError, projectApi } from "./api";
import type { Access, Question } from "./api";
import { useSpeechMute, voiceSessionId } from "./audio";
import { CapturedDetailsReview } from "./captured-details-review";
import { applyCapturedDetails } from "./captured-details";
import { Icon, Notice } from "./components";
import { useDictation } from "./dictation";
import type { ReviewDoubt } from "./review-doubt";
import { useSpeechController } from "./speech-controller";
import type { SpeechOrigin } from "./speech-controller";
import { SpeechAccess } from "./speech-mode";
import { directHelpQuestion } from "./transcript-utils";
import { VoiceStage } from "./voice-stage";
import type { VoiceState } from "./voice-stage";

type Turn = {
  id: string; client_turn_id: string; original_text: string; reviewed_text: string; question_id: string | null;
  reply_revision: number; status: "processing" | "ready" | "retryable" | "failed" | "stale";
  retry_allowed: boolean; reply: string | null; candidates: Candidate[]; reviewed?: boolean;
};
type Candidate = {
  statement: string; quote?: string; start?: number; can_draft?: boolean; can_confirm?: boolean;
  kind?: "new" | "correction" | "tentative" | "ambiguous";
};
type History = { project_version: number; turns: Turn[] };
type Submission = { project_version: number; turn: Turn };
type Message = { client_turn_id: string; reviewed_text: string; original_text: string; question_id: string | null };
type DoubtPresentation = { project_version: number; question_id: string; doubt_id: string; prompt: string; form: Question["form"] };
type MainClarification = { message: Message; version: number; kind: "question" | "mixed"; recognized: string };
type MainIntent = { project_version: number; kind: "answer" | "question" | "mixed" | "unclear" | "unavailable" };

const normalWords = (text: string) => text.trim().toLowerCase().replace(/[.!]+$/, "").replace(/\s+/g, " ");
export { directHelpQuestion };

export const conversationEnabled = import.meta.env.VITE_CONVERSATION_ENABLED === "true";

export type ActiveInGapDoubt = {
  doubt: ReviewDoubt;
  notifyStart: (doubt: ReviewDoubt) => Promise<boolean>;
  submit: (doubt: ReviewDoubt, rawText: string, recognizedText: string) => Promise<boolean>;
  skip: (doubt: ReviewDoubt) => Promise<void>;
};

export function Conversation({
  access,
  version,
  question,
  questionIndex,
  questionTotal,
  inGapDoubt,
  workflowBusy,
  workflowMessage,
  saveAnswer,
  deferAnswer,
  presentDoubtAnswer,
  upgraded,
  acknowledgeDoubt,
  onConversationBusyChange,
}: {
  access: Access;
  version: number;
  question?: Question;
  questionIndex: number;
  questionTotal: number;
  inGapDoubt?: ActiveInGapDoubt | null;
  workflowBusy: boolean;
  workflowMessage: string;
  upgraded: boolean;
  acknowledgeDoubt: () => void;
  onConversationBusyChange?: (busy: boolean) => void;
  saveAnswer: (questionId: string, value: string, key: string, recognized: string) => Promise<boolean>;
  deferAnswer: (questionId: string, revision?: number) => Promise<boolean>;
  presentDoubtAnswer: (
    questionId: string,
    value: string,
    key: string,
    recognized: string,
    doubtId: string,
    sessionId: string,
    revision: number,
  ) => Promise<boolean>;
}) {
  const muted = useSpeechMute();
  const speech = useSpeechController();
  const speechAccess = useContext(SpeechAccess);
  const voice = useDictation(text => setText(text), 3000, true);

  const [text, setText] = useState("");
  const [choiceValue, setChoiceValue] = useState("");
  const [choiceOther, setChoiceOther] = useState("");
  const [typingMode, setTypingMode] = useState(false);
  const [history, setHistory] = useState<History>({ project_version: version, turns: [] });
  const [sending, setSending] = useState(false);
  const [submittingQuestionId, setSubmittingQuestionId] = useState<string | null>(null);
  const [submittingInGap, setSubmittingInGap] = useState(false);
  const [classifying, setClassifying] = useState(false);
  const [checkingQuestion, setCheckingQuestion] = useState(false);
  const [presentation, setPresentation] = useState<DoubtPresentation | null>(null);
  const [clarification, setClarification] = useState<MainClarification>();
  const [uncertainSpeech, setUncertainSpeech] = useState<{ questionId: string; text: string }>();
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const currentVersion = Math.max(history.project_version, version);
  const sessionId = voiceSessionId(access.project_id);
  const sessionPath = `/conversation/${sessionId}`;

  const showingInGap = Boolean(inGapDoubt && !question);
  const submittingAnswer = showingInGap
    ? submittingInGap
    : Boolean(question && submittingQuestionId === question.id);
  const activeId = showingInGap ? inGapDoubt!.doubt.id : question?.id;
  const activeRevision = showingInGap ? inGapDoubt!.doubt.project_version : currentVersion;
  const compactDoubt = !showingInGap && Boolean(question?.planning?.workflow_doubt_id);
  const activePresentation = !showingInGap && presentation?.question_id === question?.id
    && presentation?.project_version === currentVersion ? presentation : null;
  const activeOrigin: SpeechOrigin = showingInGap
    ? "in_gap_clarification"
    : question?.planning?.living_proposal_id
      ? "living_brief_clarification"
      : question?.planning?.workflow_doubt_id
        ? "in_gap_clarification"
        : question?.phase === "secondary"
          ? "freelancer_followup"
          : questionIndex > 0
            ? "primary_clarification"
            : "primary_discovery";
  const activePrompt = showingInGap
    ? inGapDoubt!.doubt.prompt
    : activePresentation?.prompt ?? question?.prompt ?? "";
  const activeForm = showingInGap
    ? { kind: "long_text" as const, options: [] as string[], allow_other: false, help_text: null as string | null, visual_key: null as string | null }
    : activePresentation?.form ?? question?.form;
  const activeKey = activeId ? `${activeOrigin}:${activeId}` : "";

  const observedKeyRef = useRef<string>(activeKey);
  const observedIdRef = useRef<string | undefined>(activeId);
  const renderedVersionRef = useRef(version);
  const answerRetryRef = useRef<{ answer: string; recognized: string; key: string } | null>(null);
  const pendingTurnRef = useRef<Message | null>(null);
  const fetchDoubtKeyRef = useRef<string | undefined>(undefined);
  const mountedRef = useRef(true);
  const workspaceRef = useRef<HTMLElement>(null);
  const answerInputRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadHistory = useCallback(() => {
    const qParam = question?.id ? `&question_id=${encodeURIComponent(question.id)}` : "";
    return projectApi(access)<History>(`${sessionPath}?current_only=true${qParam}`);
  }, [access, question?.id, sessionPath]);

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    async function refresh() {
      try {
        const loaded = await loadHistory();
        if (!active) return;
        setHistory(loaded);
        if (loaded.turns.some(turn => turn.status === "processing")) {
          timer = window.setTimeout(refresh, 1500);
        }
      } catch (cause) {
        if (active) setError(cause instanceof Error ? cause.message : "Could not load conversation context.");
      }
    }
    void refresh();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [loadHistory, sending, version]);

  // Reset per-question state cleanly on real question switch so old transcripts/doubts never leak forward.
  useLayoutEffect(() => {
    renderedVersionRef.current = version;
    observedIdRef.current = activeId;
    if (observedKeyRef.current !== activeKey) {
      observedKeyRef.current = activeKey;
      voice.cancel();
      voice.clearRecognized();
      setText("");
      setChoiceValue("");
      setChoiceOther("");
      setTypingMode(false);
      setClarification(undefined);
      setUncertainSpeech(undefined);
      setNotice("");
      setError("");
      answerRetryRef.current = null;
      pendingTurnRef.current = null;
    }
  }, [activeId, activeKey, version, voice]);

  // Notify parent when client is busy speaking, typing a doubt, or awaiting explanation so incoming prompts wait.
  const activeClarification = !showingInGap && clarification && clarification.message.question_id === question?.id
    ? clarification : undefined;
  const clarificationTurn = activeClarification && history.turns.find(turn =>
    turn.client_turn_id === activeClarification.message.client_turn_id);
  const explanationReady = Boolean(
    clarificationTurn?.status === "ready" && clarificationTurn.reply && clarificationTurn.reply_revision === currentVersion,
  );
  const conversationBusy = voice.listening || voice.processing || sending || classifying
    || submittingAnswer || Boolean(text.trim()) || Boolean(activeClarification);

  useEffect(() => {
    onConversationBusyChange?.(conversationBusy);
  }, [conversationBusy, onConversationBusyChange]);

  const spokenPromptText = activeForm?.kind === "single_choice" && activeForm.options.length
    ? [activePrompt, ...activeForm.options.map(opt => opt === "__other" ? "Other" : opt), ...(activeForm.allow_other ? ["Other"] : [])].join(". ")
    : activePrompt;

  const claimAndSpeakFreelancerDoubt = useCallback(async (q: Question, speakAfterClaim: boolean) => {
    const fetchKey = `${q.id}:${currentVersion}`;
    if (checkingQuestion || fetchDoubtKeyRef.current === fetchKey) return;
    fetchDoubtKeyRef.current = fetchKey;
    setCheckingQuestion(true);
    setError("");
    try {
      const saved = await projectApi(access)<DoubtPresentation>(`${sessionPath}/doubts/${q.id}`, {
        method: "POST",
        body: { expected_project_version: currentVersion },
      });
      if (!mountedRef.current || observedIdRef.current !== q.id) return;
      setPresentation(saved);
      const promptToSpeak = saved.form.kind === "single_choice" && saved.form.options.length
        ? [saved.prompt, ...saved.form.options, ...(saved.form.allow_other ? ["Other"] : [])].join(". ")
        : saved.prompt;
      speech.reportDisplayed(q.id, saved.project_version, activeOrigin, promptToSpeak);
      if (speakAfterClaim) {
        speech.speak({
          id: q.id,
          revision: saved.project_version,
          origin: activeOrigin,
          text: promptToSpeak,
          auto: true,
        });
      }
    } catch (cause) {
      fetchDoubtKeyRef.current = undefined;
      if (mountedRef.current) {
        setPresentation(null);
        setError(cause instanceof Error ? cause.message : "Could not open the follow-up question.");
      }
    } finally {
      if (mountedRef.current) setCheckingQuestion(false);
    }
  }, [access, activeOrigin, checkingQuestion, currentVersion, sessionPath, speech]);

  // Authoritative auto-playback for any displayed active question across every origin & mode.
  const ensureQuestionSpoken = useEffectEvent(() => {
    if (!activeId || !activePrompt) return;
    speech.reportDisplayed(activeId, activeRevision, activeOrigin, spokenPromptText);
    if (muted || !speech.supported) return;
    if (workflowBusy && !showingInGap && !compactDoubt) return;
    if (voice.listening || voice.processing || sending || classifying || submittingAnswer || activeClarification) return;

    if (compactDoubt && question && !activePresentation) {
      void claimAndSpeakFreelancerDoubt(question, true);
      return;
    }
    if (speech.hasSpoken(activeId, activeRevision, activeOrigin, spokenPromptText)) return;
    speech.speak({
      id: activeId,
      revision: activeRevision,
      origin: activeOrigin,
      text: spokenPromptText,
      auto: true,
    });
  });

  useEffect(() => {
    ensureQuestionSpoken();
  }, [
    activeId,
    activeRevision,
    activeOrigin,
    spokenPromptText,
    muted,
    workflowBusy,
    showingInGap,
    compactDoubt,
    voice.listening,
    voice.processing,
    sending,
    classifying,
    submittingAnswer,
    activePresentation,
    activeClarification,
  ]);

  // Automatically read client-initiated doubt explanation aloud once ready, preserving active question state.
  useEffect(() => {
    if (!clarificationTurn || !explanationReady || !clarificationTurn.reply || muted || !speech.supported) return;
    if (voice.listening || sending || classifying) return;
    speech.reportDisplayed(clarificationTurn.id, currentVersion, "doubt_explanation", clarificationTurn.reply);
    speech.speak({
      id: clarificationTurn.id,
      revision: currentVersion,
      origin: "doubt_explanation",
      text: clarificationTurn.reply,
      auto: true,
    });
  }, [clarificationTurn, explanationReady, currentVersion, muted, speech, voice.listening, sending, classifying]);

  async function classifyInput(item: Question, words: string) {
    const revision = currentVersion;
    setClassifying(true); setError(""); setNotice("");
    let intent: MainIntent["kind"] = "unavailable";
    let stale = false;
    try {
      const decision = await projectApi(access)<MainIntent>(`${sessionPath}/main-intent`, {
        method: "POST",
        body: { question_id: item.id, expected_project_version: revision, transcript: words },
      });
      stale = decision.project_version !== revision;
      intent = decision.kind;
    } catch (cause) {
      stale = cause instanceof ApiError && cause.status === 409;
    } finally {
      if (mountedRef.current) setClassifying(false);
    }
    if (stale || item.id !== observedIdRef.current || renderedVersionRef.current > revision) {
      setNotice("The project question changed. Your text is still available.");
      return;
    }
    if (upgraded && (intent === "unavailable" || intent === "unclear" || intent === "answer") && directHelpQuestion(words)) {
      intent = "question";
    }
    return { intent, revision };
  }

  async function askDoubt(item: Question, words: string, kind: MainClarification["kind"], revision: number, recognized: string) {
    const message: Message = {
      client_turn_id: crypto.randomUUID(),
      original_text: recognized || words,
      reviewed_text: words,
      question_id: item.id,
    };
    const routed: MainClarification = { message, version: revision, kind, recognized };
    setClarification(routed);
    setUncertainSpeech(undefined);
    setText("");
    voice.clearRecognized();
    pendingTurnRef.current = message;
    acknowledgeDoubt();
    await sendDoubtTurn(message, false, routed);
  }

  async function sendDoubtTurn(message: Message, retry = false, main?: MainClarification) {
    if (sending || voice.listening) return;
    speech.stop();
    setSending(true); setError(""); setNotice("");
    try {
      const latest = await loadHistory();
      if (main && (latest.project_version !== main.version || message.question_id !== observedIdRef.current)) {
        setClarification(undefined);
        setText(message.reviewed_text);
        setTypingMode(true);
        setNotice("The project question changed. Your message is still available.");
        return;
      }
      const saved = await projectApi(access)<Submission>(`${sessionPath}/turns`, {
        method: "POST",
        body: {
          ...message,
          expected_project_version: latest.project_version,
          retry,
          explain_current_question: Boolean(main),
        },
      });
      setHistory({
        project_version: saved.project_version,
        turns: [...latest.turns.filter(turn => turn.id !== saved.turn.id), saved.turn].slice(-8),
      });
      if (pendingTurnRef.current?.client_turn_id === message.client_turn_id) {
        pendingTurnRef.current = null;
      }
      if (main?.kind === "mixed" && saved.turn.status === "ready" && saved.turn.reply_revision === saved.project_version) {
        const answers = saved.turn.candidates.filter(candidate => candidate.can_draft && candidate.quote);
        const supported = [...new Set(answers.map(candidate => candidate.quote!))];
        if (supported.length) {
          setText(supported.join("\n"));
        } else {
          setNotice("Please also enter or confirm your answer below once the explanation helps.");
        }
      }
    } catch (cause) {
      setError(cause instanceof ApiError && cause.status === 409
        ? "The project changed. Please send again."
        : cause instanceof Error ? cause.message : "Could not reach BriefReady.");
    } finally {
      if (mountedRef.current) setSending(false);
    }
  }

  async function handleSpeechComplete(words: string, questionSnapshot?: string) {
    const clean = words.trim();
    if (!clean) return;
    if (showingInGap && inGapDoubt) {
      setText(clean);
      void inGapDoubt.notifyStart(inGapDoubt.doubt);
      return;
    }
    if (!question || questionSnapshot !== question.id) {
      setText(clean);
      setTypingMode(true);
      return;
    }
    const routed = await classifyInput(question, clean);
    if (!routed) return;
    if (routed.intent === "question" || routed.intent === "mixed") {
      await askDoubt(question, clean, routed.intent, routed.revision, clean);
      return;
    }
    if (activeForm?.kind === "single_choice") {
      const option = activeForm.options.find(opt => normalWords(opt) === normalWords(clean));
      if (option) setChoiceValue(option);
      else if (activeForm.allow_other) { setChoiceValue("__other"); setChoiceOther(clean.slice(0, 500)); }
    }
    setText(clean);
    if (routed.intent !== "answer") {
      setUncertainSpeech({ questionId: question.id, text: clean });
    }
  }

  function startCapture() {
    if (speech.speaking) speech.stop();
    const snapId = activeId;
    if (showingInGap && inGapDoubt) {
      void inGapDoubt.notifyStart(inGapDoubt.doubt);
    } else if (compactDoubt && question && !activePresentation) {
      void claimAndSpeakFreelancerDoubt(question, false);
    }
    setUncertainSpeech(undefined);
    setError("");
    setTypingMode(false);
    voice.capture({
      complete: words => { void handleSpeechComplete(words, snapId); },
    });
  }

  function toggleMic() {
    if (voice.listening) {
      voice.toggle();
      return;
    }
    startCapture();
  }

  function toggleTypingMode() {
    if (voice.listening) voice.toggle();
    else if (speech.speaking) speech.stop();
    setTypingMode(prev => {
      const next = !prev;
      if (next) {
        requestAnimationFrame(() => answerInputRef.current?.focus());
      }
      return next;
    });
  }

  function manualSpeakActive() {
    if (!activeId || !activePrompt) return;
    if (speech.speaking && speech.activeRequest?.id === activeId) {
      speech.stop();
      return;
    }
    if (compactDoubt && question && !activePresentation) {
      void claimAndSpeakFreelancerDoubt(question, true);
      return;
    }
    speech.speak({
      id: activeId,
      revision: activeRevision,
      origin: activeOrigin,
      text: spokenPromptText,
      auto: false,
    });
  }

  async function submitUnifiedAnswer(formEl: HTMLFormElement) {
    if (!activeId || voice.listening || submittingAnswer || sending || classifying) return;
    speech.stop();

    if (showingInGap && inGapDoubt) {
      const reviewed = applyCapturedDetails(text.trim(), activePrompt, new FormData(formEl));
      if (!reviewed) return;
      setSubmittingInGap(true);
      setError("");
      try {
        const ok = await inGapDoubt.submit(inGapDoubt.doubt, reviewed, voice.recognized);
        if (ok) {
          setText("");
          voice.clearRecognized();
        }
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : "Could not save clarification.");
      } finally {
        if (mountedRef.current) setSubmittingInGap(false);
      }
      return;
    }

    if (!question) return;
    const rawValue = activeForm?.kind === "single_choice"
      ? (choiceValue === "__other" ? choiceOther : choiceValue).trim()
      : text.trim();
    if (!rawValue) return;

    const recognized = voice.recognized;
    // Check if typed answer is actually a doubt/question before committing as a formal answer.
    if (upgraded && activeForm?.kind !== "single_choice" && !recognized && rawValue.length <= 3000) {
      const routed = await classifyInput(question, rawValue);
      if (!routed) return;
      if (routed.intent === "question" || routed.intent === "mixed") {
        await askDoubt(question, rawValue, routed.intent, routed.revision, "");
        return;
      }
    }

    const reviewDetails = !compactDoubt && activeForm?.kind !== "single_choice";
    const reviewed = reviewDetails
      ? applyCapturedDetails(rawValue, activePrompt, new FormData(formEl))
      : rawValue;

    if (answerRetryRef.current?.answer !== reviewed || answerRetryRef.current.recognized !== recognized) {
      answerRetryRef.current = { answer: reviewed, recognized, key: crypto.randomUUID() };
    }

    const submittedId = question.id;
    setSubmittingQuestionId(submittedId);
    setError("");
    try {
      const ok = activePresentation
        ? await presentDoubtAnswer(
            question.id, reviewed, answerRetryRef.current.key, recognized,
            activePresentation.doubt_id, sessionId, activePresentation.project_version,
          )
        : await saveAnswer(question.id, reviewed, answerRetryRef.current.key, recognized);
      if (ok && mountedRef.current) {
        setText("");
        setChoiceValue("");
        setChoiceOther("");
        setClarification(undefined);
        setUncertainSpeech(undefined);
        voice.clearRecognized();
        answerRetryRef.current = null;
      }
    } finally {
      if (mountedRef.current) setSubmittingQuestionId(curr => (curr === submittedId ? null : curr));
    }
  }

  async function deferOrSkip() {
    if (!activeId || voice.listening || submittingAnswer) return;
    speech.stop();
    if (showingInGap && inGapDoubt) {
      setSubmittingInGap(true);
      try {
        await inGapDoubt.skip(inGapDoubt.doubt);
        setText("");
        voice.clearRecognized();
      } catch (cause) {
        setError(cause instanceof Error ? cause.message : "Could not skip clarification.");
      } finally {
        if (mountedRef.current) setSubmittingInGap(false);
      }
      return;
    }
    if (question) {
      void deferAnswer(question.id, activePresentation?.project_version);
    }
  }

  const activeHere = Boolean(activeId && speech.activeRequest?.id === activeId);
  const voiceState: VoiceState = voice.listening
    ? "listening"
    : speech.playing && activeHere
      ? "speaking"
      : speech.speaking && activeHere
        ? "preparing-audio"
        : classifying
          ? "routing"
          : sending || checkingQuestion || submittingAnswer
            ? "thinking"
            : text.trim() && voice.recognized
              ? "review"
              : "ready";

  const activeTag = showingInGap
    ? "Quick clarification"
    : question?.planning?.workflow_doubt_id
      ? "Quick clarification"
      : question?.planning?.living_proposal_id
        ? "Change follow-up"
        : question?.phase === "secondary"
          ? "Freelancer follow-up"
          : "Project requirements";

  const showEditor = !voice.listening && (typingMode || Boolean(text.trim()) || activeForm?.kind === "single_choice");
  const currentAnswerReady = activeForm?.kind === "single_choice"
    ? Boolean((choiceValue === "__other" ? choiceOther : choiceValue).trim())
    : Boolean(text.trim());
  const progressValue = showingInGap ? Math.max(1, questionTotal) : Math.max(1, questionIndex + 1);
  const progressMax = Math.max(progressValue, questionTotal > 1 ? questionTotal : 4);

  return <section ref={workspaceRef} className="card item-card elevated voice-workspace stack" aria-label="Project discovery">
    {activeId && activePrompt ? <>
      <header className="voice-question stack compact">
        <div className="voice-question-meta actions spread">
          <span className="voice-meta-brand">BriefReady</span>
          <span className="voice-meta-tag">{activeTag}</span>
        </div>
        <progress className="voice-progress" aria-label="Question progress" max={progressMax} value={progressValue}/>
        <h2 id={`question-${activeId}`} tabIndex={-1}>{activePrompt}</h2>
        <div className="actions">
          {speech.supported && (speech.autoplayBlocked && activeHere ? (
            <button type="button" className="speech-play-prompt" onClick={manualSpeakActive}>
              <Icon name="volume" size={16}/> Play question aloud
            </button>
          ) : (
            <button type="button" className="quiet speech-indicator"
              disabled={muted || voice.listening || checkingQuestion || sending || classifying}
              onClick={manualSpeakActive}>
              <Icon name="volume" size={16}/>
              {speech.speaking && activeHere
                ? (speech.playing ? "Reading question aloud..." : "Preparing audio...")
                : "Read question aloud"}
            </button>
          ))}
        </div>
      </header>

      <form className="stack" onSubmit={event => {
        event.preventDefault();
        void submitUnifiedAnswer(event.currentTarget);
      }}>
        <VoiceStage
          state={voiceState}
          level={voice.level}
          supported={voice.supported}
          disabled={sending || reviewingOrBusy(submittingAnswer, checkingQuestion, classifying)}
          toggle={toggleMic}
          stop={speech.stop}
          typeInstead={toggleTypingMode}
          typingMode={typingMode}
          liveFinal={text}
          liveInterim={voice.interim}
        >
          {showEditor && activeForm?.kind === "single_choice" && <div className="choices voice-choices">
            {[...activeForm.options, ...(activeForm.allow_other ? ["__other"] : [])].map(option => (
              <label className="choice" key={option}>
                <input type="radio" name={`choice-${activeId}`} value={option}
                  checked={choiceValue === option} onChange={() => setChoiceValue(option)} required/>
                {option === "__other" ? "Other" : option}
              </label>
            ))}
            {choiceValue === "__other" && <label>Your option
              <input value={choiceOther} onChange={event => setChoiceOther(event.target.value)} maxLength={500} required/>
            </label>}
          </div>}

          {showEditor && activeForm?.kind !== "single_choice" && <div className="stack compact voice-editor-block">
            <textarea
              ref={answerInputRef}
              aria-label="Your answer"
              rows={activeForm?.kind === "short_text" ? 2 : 3}
              maxLength={activeForm?.kind === "short_text" ? 500 : 30000}
              placeholder={typingMode ? "Type your answer or ask BriefReady a question..." : "Review or edit your answer..."}
              value={text}
              disabled={sending || submittingAnswer || classifying}
              onChange={event => setText(event.target.value)}
            />
            {!compactDoubt && !showingInGap && text.trim() && (
              <CapturedDetailsReview text={text} prompt={activePrompt} disabled={submittingAnswer || sending}/>
            )}
          </div>}

          {(showEditor || !currentAnswerReady) && <div className="actions spread voice-submit-row">
            <div className="actions">
              {currentAnswerReady && !voice.listening && (
                <button className="primary" disabled={sending || submittingAnswer || classifying || workflowBusy && !showingInGap}>
                  {submittingAnswer ? "Saving..." : "Send answer"}
                </button>
              )}
              {voice.recognized && !voice.listening && voice.supported && (
                <button type="button" className="quiet" disabled={sending || submittingAnswer} onClick={() => {
                  setText(""); voice.clearRecognized(); startCapture();
                }}>Clear and speak again</button>
              )}
              {uncertainSpeech?.questionId === activeId && question && !showingInGap && (
                <button type="button" className="quiet" onClick={() => {
                  void askDoubt(question, uncertainSpeech.text, "question", currentVersion, voice.recognized);
                }}>Ask BriefReady instead</button>
              )}
            </div>
            <button type="button" className="quiet" disabled={voice.listening || submittingAnswer || workflowBusy && !showingInGap}
              onClick={() => void deferOrSkip()}>
              {showingInGap ? "Skip" : "Not sure / decide later"}
            </button>
          </div>}
        </VoiceStage>
      </form>
    </> : (
      <div className="stack compact">
        <div className="voice-question-meta actions spread">
          <span className="voice-meta-brand">BriefReady</span>
          <span className="voice-meta-tag">Preparing next step</span>
        </div>
        {workflowBusy && <p className="muted" role="status">{workflowMessage}</p>}
      </div>
    )}

    {activeClarification && <section className="voice-clarification stack compact" aria-label="Clarification about the current question" aria-live="polite">
      <div><h3>Your question</h3><p className="preserve">{activeClarification.message.reviewed_text}</p></div>
      {explanationReady && clarificationTurn?.reply ? <>
        <div><h3>BriefReady’s explanation</h3><p className="preserve">{clarificationTurn.reply}</p></div>
        <p className="muted small">The question above is still open. Answer when ready or ask another question.</p>
        {speech.supported && <button className="quiet speech-indicator" type="button"
          disabled={muted || classifying || sending || voice.listening}
          onClick={() => {
            if (speech.speaking && speech.activeRequest?.id === clarificationTurn.id) speech.stop();
            else if (clarificationTurn.reply) speech.speak({
              id: clarificationTurn.id,
              revision: currentVersion,
              origin: "doubt_explanation",
              text: clarificationTurn.reply,
              auto: false,
            });
          }}>
          <Icon name="volume" size={15}/>
          {speech.speaking && speech.activeRequest?.id === clarificationTurn.id ? "Stop reading" : "Read explanation aloud"}
        </button>}
      </> : sending || clarificationTurn?.status === "processing"
        ? <p role="status">Preparing an explanation...</p>
        : <><p className="muted small">An explanation is unavailable right now. Your question above is still open.</p>
          {(!clarificationTurn || clarificationTurn.retry_allowed) && activeClarification.version === currentVersion &&
            <button type="button" className="quiet" disabled={sending || submittingAnswer}
              onClick={() => void sendDoubtTurn(activeClarification.message, true, activeClarification)}>
              Retry explanation
            </button>}
        </>}
    </section>}

    <Notice message={error} error/><Notice message={notice}/><Notice message={voice.message}/><Notice message={speech.message}/>
    {(voice.supported || speech.supported) && (
      <p className="muted small">
        {speechAccess
          ? "Audio is processed with Azure Speech and falls back to your browser if unavailable."
          : "Audio is processed through your browser's speech service."}
      </p>
    )}
  </section>;
}

function reviewingOrBusy(submitting: boolean, checking: boolean, classifying: boolean) {
  return submitting || checking || classifying;
}
