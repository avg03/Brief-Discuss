import { useContext, useEffect, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import { meterMicrophone, ownAudio } from "./audio";
import { SpeechAccess } from "./speech-mode";
import { appendUniqueTranscript } from "./transcript-utils";

export { appendUniqueTranscript };

type SpeechResult = ArrayLike<{ transcript: string }> & { isFinal?: boolean };
type Speech = {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((event: { resultIndex: number; results: ArrayLike<SpeechResult> }) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
};
type VoiceTurn = { complete: (text: string) => void; pauseMs?: number; scopeKey?: string };
const speechWindow = window as Window & {
  SpeechRecognition?: new () => Speech;
  webkitSpeechRecognition?: new () => Speech;
};

export function useDictation(setText: Dispatch<SetStateAction<string>>, maxLength: number, visualize = false) {
  const access = useContext(SpeechAccess);
  const [message, setMessage] = useState("");
  const [listening, setListening] = useState(false);
  const [processing, setProcessing] = useState(false);
  const [recognized, setRecognized] = useState("");
  const [interim, setInterim] = useState("");
  const [level, setLevel] = useState(0);
  const browserMeter = useRef<AbortController | undefined>(undefined);
  const current = useRef<Speech | null>(null);
  const stopBrowser = useRef<(() => void) | undefined>(undefined);
  const releaseAudio = useRef<(() => void) | undefined>(undefined);
  const managedTurn = useRef<{ stop: () => void; cancel: () => void } | undefined>(undefined);
  const captureSessionRef = useRef(0);
  const Recognition = speechWindow.SpeechRecognition ?? speechWindow.webkitSpeechRecognition;
  const canOpenMicrophone = typeof navigator.mediaDevices?.getUserMedia === "function";

  const cancelActive = () => {
    captureSessionRef.current += 1;
    const recognizer = current.current;
    if (recognizer) {
      const end = recognizer.onend;
      end?.();
      try { recognizer.abort(); } catch { /* Capture may have already ended. */ }
    }
    managedTurn.current?.cancel();
    managedTurn.current = undefined;
    browserMeter.current?.abort();
    browserMeter.current = undefined;
    releaseAudio.current?.();
    releaseAudio.current = undefined;
    setListening(false);
    setProcessing(false);
    setInterim("");
    setLevel(0);
  };

  useEffect(() => () => {
    cancelActive();
  }, []);

  function toggle() { capture(); }

  function capture(turn?: VoiceTurn, browserFallback = false) {
    if (managedTurn.current) {
      setProcessing(true);
      managedTurn.current.stop();
      return;
    }
    if (current.current) {
      stopBrowser.current?.();
      return;
    }

    const sessionToken = ++captureSessionRef.current;
    let words = "";
    let heardSpeech = false;
    let lastLevelReset = 0;
    let silenceTimer: number | undefined;
    let limitTimer: number | undefined;

    function isCurrentSession() {
      return captureSessionRef.current === sessionToken;
    }
    function finishTurn(deliver: boolean) {
      window.clearTimeout(silenceTimer);
      window.clearTimeout(limitTimer);
      setProcessing(false);
      if (deliver && isCurrentSession()) turn?.complete(words);
    }
    function scheduleStop(stop: () => void, delay = turn?.pauseMs) {
      if (!delay) return;
      window.clearTimeout(silenceTimer);
      silenceTimer = window.setTimeout(stop, delay);
    }
    function beginShortTurn(stop: () => void) {
      if (!turn?.pauseMs) return;
      scheduleStop(stop, heardSpeech ? turn.pauseMs : 12000);
      limitTimer = window.setTimeout(stop, 30000);
    }
    function showAudioLevel(value: number, stop: () => void) {
      if (!isCurrentSession()) return;
      setLevel(value);
      const now = performance.now();
      if (turn?.pauseMs && heardSpeech && value >= 0.14 && now - lastLevelReset >= 250) {
        lastLevelReset = now;
        scheduleStop(stop);
      }
    }
    function append(segment: string) {
      if (!isCurrentSession()) return;
      const cleaned = segment.trim();
      if (!cleaned) return;
      heardSpeech = true;
      words = appendUniqueTranscript(words, cleaned, maxLength);
      setInterim("");
      setText(prev => appendUniqueTranscript(prev, cleaned, maxLength));
      setRecognized(prev => appendUniqueTranscript(prev, cleaned, maxLength));
    }

    if (access && !browserFallback && canOpenMicrophone) {
      const controller = new AbortController();
      const controls = { stop: cancel, cancel };
      const release = ownAudio(cancel, false);
      const startupTimer = window.setTimeout(() => {
        controller.abort();
        finish(true);
      }, 12_000);
      function finish(failed = false, cancelled = false) {
        if (managedTurn.current !== controls) return;
        window.clearTimeout(startupTimer);
        managedTurn.current = undefined;
        release();
        setListening(false);
        setInterim(""); setLevel(0);
        finishTurn(!failed && !cancelled);
        if (failed && isCurrentSession() && Recognition && !words) capture(turn, true);
        else if (failed && isCurrentSession()) {
          setMessage("Azure Speech became unavailable. Review any captured text or continue by typing.");
        }
      }
      function cancel() { controller.abort(); finish(false, true); }
      managedTurn.current = controls;
      setMessage(""); setListening(true); setProcessing(false); setInterim("");
      void import("./managed-speech").then(({ startManagedRecognition }) =>
        startManagedRecognition(access, controller.signal, segment => {
          append(segment);
          scheduleStop(controls.stop);
        }, finish, visualize ? { interim: segment => {
          if (!isCurrentSession()) return;
          setInterim(segment);
          if (segment.trim()) {
            heardSpeech = true;
            scheduleStop(controls.stop);
          }
        }, level: value => showAudioLevel(value, controls.stop) } : undefined))
        .then(stop => {
          if (!isCurrentSession()) { stop(); return; }
          window.clearTimeout(startupTimer);
          controls.stop = () => { setProcessing(true); stop(); };
          if (managedTurn.current === controls) beginShortTurn(controls.stop);
        }, () => { if (!controller.signal.aborted) finish(true); });
      return;
    }

    if (!Recognition) {
      setMessage("This browser does not support dictation. You can continue by typing.");
      return;
    }
    try {
      const recognizer = new Recognition();
      let stopTimer: number | undefined;
      function finish(deliver: boolean) {
        if (current.current !== recognizer) return;
        window.clearTimeout(stopTimer);
        recognizer.onresult = recognizer.onerror = recognizer.onend = null;
        current.current = null;
        stopBrowser.current = undefined;
        releaseAudio.current?.();
        releaseAudio.current = undefined;
        setListening(false);
        browserMeter.current?.abort();
        browserMeter.current = undefined;
        setInterim(""); setLevel(0);
        finishTurn(deliver);
      }
      releaseAudio.current = ownAudio(() => { finish(false); recognizer.abort(); }, false);
      current.current = recognizer;
      recognizer.lang = navigator.language || "en";
      recognizer.continuous = true;
      recognizer.interimResults = visualize;
      const stop = () => {
        if (stopTimer !== undefined || current.current !== recognizer) return;
        window.clearTimeout(silenceTimer);
        window.clearTimeout(limitTimer);
        setProcessing(true);
        stopTimer = window.setTimeout(() => {
          finish(true);
          try { recognizer.abort(); } catch { /* Capture may have already ended. */ }
          if (isCurrentSession()) setMessage("Voice input ended early. Review any captured text before continuing.");
        }, 2_000);
        try { recognizer.stop(); } catch { finish(true); }
      };
      stopBrowser.current = stop;
      recognizer.onresult = event => {
        if (current.current !== recognizer || !isCurrentSession()) return;
        const results = Array.from(event.results).slice(event.resultIndex ?? 0);
        const finals = results.filter(result => result.isFinal !== false).map(result => result[0]?.transcript).join(" ");
        const partials = results.filter(result => result.isFinal === false).map(result => result[0]?.transcript).join(" ");
        if (finals.trim()) append(finals);
        else setInterim(partials.trim());
        if (results.some(result => result[0]?.transcript.trim())) {
          heardSpeech = true;
          scheduleStop(stop);
        }
      };
      recognizer.onend = () => finish(true);
      recognizer.onerror = () => {
        if (current.current !== recognizer) return;
        finish(false);
        if (isCurrentSession()) setMessage("Voice input is unavailable. You can continue by typing.");
      };
      setMessage(browserFallback || access ? "Azure Speech is unavailable. Using browser dictation." : "");
      setListening(true); setProcessing(false); setInterim("");
      recognizer.start();
      beginShortTurn(stop);
      if (visualize && canOpenMicrophone) {
        const controller = new AbortController();
        browserMeter.current = controller;
        void navigator.mediaDevices.getUserMedia({ audio: true }).then(stream => {
          const closeTracks = () => stream.getTracks().forEach(track => track.stop());
          if (controller.signal.aborted) { closeTracks(); return; }
          let closeMeter: (() => void) | undefined;
          try { closeMeter = meterMicrophone(stream, value => showAudioLevel(value, stop)); }
          catch { closeTracks(); return; }
          controller.signal.addEventListener("abort", () => { closeMeter?.(); closeTracks(); }, { once: true });
        }).catch(() => {});
      }
    } catch {
      finishTurn(false);
      releaseAudio.current?.();
      releaseAudio.current = undefined;
      current.current = null;
      stopBrowser.current = undefined;
      setListening(false); setProcessing(false);
      setMessage("Voice input could not start. You can continue by typing.");
    }
  }

  const supported = Boolean(Recognition || access && canOpenMicrophone);
  return {
    listening,
    processing,
    message,
    recognized,
    interim,
    level,
    clearRecognized: () => setRecognized(""),
    cancel: cancelActive,
    supported,
    toggle,
    capture,
  };
}
