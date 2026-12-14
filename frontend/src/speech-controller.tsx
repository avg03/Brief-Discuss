import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { Access } from "./api";
import { AutoplayBlockedError, isAudioPlaying, isMicCapturing, ownAudio, unlockPlaybackSession, useSpeechMute } from "./audio";
import { SpeechAccess } from "./speech-mode";

export type SpeechOrigin =
  | "primary_discovery"
  | "primary_clarification"
  | "freelancer_followup"
  | "in_gap_clarification"
  | "conversational_clarification"
  | "recommendation_approval"
  | "living_brief_clarification"
  | "doubt_explanation";

export type PlaybackState =
  | "pending"
  | "initializing"
  | "starting"
  | "playing"
  | "completed"
  | "failed"
  | "cancelled";

export type PlaybackRequest = {
  id: string;
  revision: number;
  origin: SpeechOrigin;
  text: string;
  state: PlaybackState;
  attempts: number;
  generation: number;
  autoplayBlocked?: boolean;
  fallbackUsed?: boolean;
};

export type SpeechDiagnosticEvent = {
  timestamp: string;
  event: string;
  id: string;
  revision: number;
  origin: SpeechOrigin;
  state: PlaybackState;
  attempt: number;
  generation: number;
  detail?: string;
};

type SpeakOptions = {
  id: string;
  revision: number;
  origin: SpeechOrigin;
  text: string;
  auto?: boolean;
  onStarted?: () => void;
  onCompleted?: () => void;
};

type SpeechControllerContextValue = {
  supported: boolean;
  speaking: boolean;
  playing: boolean;
  autoplayBlocked: boolean;
  state: PlaybackState | "idle";
  message: string;
  activeRequest: PlaybackRequest | null;
  reportDisplayed: (id: string, revision: number, origin: SpeechOrigin, text: string) => void;
  speak: (options: SpeakOptions) => void;
  replay: () => void;
  stop: () => void;
  hasSpoken: (id: string, revision: number, origin: SpeechOrigin, text: string) => boolean;
};

type TestSpeechConfig = {
  startupTimeoutMs?: number;
  retryDelayMs?: number;
};

const SpeechControllerContext = createContext<SpeechControllerContextValue | null>(null);

function completionKey(id: string, revision: number, origin: SpeechOrigin, text: string) {
  return `${origin}:${id}:${revision}:${text.trim()}`;
}

function logEvent(entry: SpeechDiagnosticEvent) {
  const win = window as Window & { __briefreadySpeechLog?: SpeechDiagnosticEvent[] };
  win.__briefreadySpeechLog = [...(win.__briefreadySpeechLog ?? []).slice(-59), entry];
  if (typeof console !== "undefined" && console.debug) {
    console.debug(
      `[BriefReady Speech] ${entry.event} id=${entry.id} rev=${entry.revision} origin=${entry.origin} state=${entry.state} attempt=${entry.attempt} gen=${entry.generation}${entry.detail ? ` detail=${entry.detail}` : ""}`,
    );
  }
}

export function SpeechControllerProvider({
  access,
  children,
}: {
  access?: Access;
  children: ReactNode;
}) {
  const muted = useSpeechMute();
  const browserSupported = typeof window !== "undefined"
    && "speechSynthesis" in window
    && "SpeechSynthesisUtterance" in window;
  const supported = Boolean(access) || browserSupported;

  const [activeRequest, setActiveRequest] = useState<PlaybackRequest | null>(null);
  const [message, setMessage] = useState("");

  const generationRef = useRef(0);
  const activeCancelRef = useRef<(() => void) | undefined>(undefined);
  const completedKeysRef = useRef(new Set<string>());
  const displayedKeysRef = useRef(new Set<string>());
  const lastOptionsRef = useRef<SpeakOptions | null>(null);
  const activeMetaRef = useRef<PlaybackRequest | null>(null);
  const accessRef = useRef(access);
  accessRef.current = access;
  const mutedRef = useRef(muted);
  mutedRef.current = muted;

  const updateActive = useCallback((next: PlaybackRequest | null) => {
    activeMetaRef.current = next;
    setActiveRequest(next);
  }, []);

  const stop = useCallback(() => {
    generationRef.current += 1;
    const prior = activeMetaRef.current;
    activeCancelRef.current?.();
    activeCancelRef.current = undefined;
    if (prior && !["completed", "failed", "cancelled"].includes(prior.state)) {
      const cancelled = { ...prior, state: "cancelled" as const };
      updateActive(cancelled);
      logEvent({
        timestamp: new Date().toISOString(),
        event: "playback_cancelled",
        id: prior.id,
        revision: prior.revision,
        origin: prior.origin,
        state: "cancelled",
        attempt: prior.attempts,
        generation: prior.generation,
      });
    }
  }, [updateActive]);

  useEffect(() => {
    const prime = () => unlockPlaybackSession();
    window.addEventListener("pointerdown", prime, { passive: true });
    window.addEventListener("keydown", prime, { passive: true });
    return () => {
      window.removeEventListener("pointerdown", prime);
      window.removeEventListener("keydown", prime);
    };
  }, []);

  useEffect(() => () => {
    stop();
  }, [stop]);

  const reportDisplayed = useCallback((id: string, revision: number, origin: SpeechOrigin, text: string) => {
    const key = completionKey(id, revision, origin, text);
    if (displayedKeysRef.current.has(key)) return;
    displayedKeysRef.current.add(key);
    logEvent({
      timestamp: new Date().toISOString(),
      event: "question_displayed",
      id,
      revision,
      origin,
      state: "pending",
      attempt: 0,
      generation: generationRef.current,
    });
  }, []);

  const hasSpoken = useCallback((id: string, revision: number, origin: SpeechOrigin, text: string) => {
    return completedKeysRef.current.has(completionKey(id, revision, origin, text));
  }, []);

  const runBrowserSynthesis = useCallback((
    req: PlaybackRequest,
    gen: number,
    startupTimeoutMs: number,
    fallback: boolean,
    onStarted?: () => void,
    onCompleted?: () => void,
  ) => {
    if (generationRef.current !== gen) return;
    if (!browserSupported) {
      const failed: PlaybackRequest = { ...req, state: "failed", fallbackUsed: fallback };
      updateActive(failed);
      setMessage("Speech playback is unavailable. The text is visible above.");
      logEvent({
        timestamp: new Date().toISOString(),
        event: "playback_failed",
        id: req.id,
        revision: req.revision,
        origin: req.origin,
        state: "failed",
        attempt: req.attempts,
        generation: gen,
        detail: "browser_speech_unsupported",
      });
      return;
    }

    const startingReq: PlaybackRequest = { ...req, state: "starting", fallbackUsed: fallback };
    updateActive(startingReq);
    if (fallback) setMessage("Azure Speech is unavailable. Using browser playback.");

    const utterance = new SpeechSynthesisUtterance(req.text);
    utterance.lang = navigator.language || "en";
    let settled = false;
    let started = false;
    const watchdog = window.setTimeout(() => {
      if (!settled && !started && generationRef.current === gen) {
        cleanup();
        window.speechSynthesis.cancel();
        const blockedReq: PlaybackRequest = { ...startingReq, state: "failed", autoplayBlocked: true };
        updateActive(blockedReq);
        setMessage("Audio playback was paused by the browser. Click Play aloud to listen.");
        logEvent({
          timestamp: new Date().toISOString(),
          event: "playback_autoplay_blocked",
          id: req.id,
          revision: req.revision,
          origin: req.origin,
          state: "failed",
          attempt: req.attempts,
          generation: gen,
          detail: "browser_startup_timeout",
        });
      }
    }, Math.min(startupTimeoutMs, 4000));

    const release = ownAudio(() => {
      if (settled) return;
      settled = true;
      cleanup();
      window.speechSynthesis.cancel();
    }, true);

    function cleanup() {
      window.clearTimeout(watchdog);
      utterance.onstart = utterance.onend = utterance.onerror = null;
      if (activeCancelRef.current === cancel) activeCancelRef.current = undefined;
      release();
    }
    function cancel() {
      if (settled) return;
      settled = true;
      cleanup();
      window.speechSynthesis.cancel();
    }
    activeCancelRef.current = cancel;

    utterance.onstart = () => {
      if (settled || generationRef.current !== gen) return;
      started = true;
      window.clearTimeout(watchdog);
      completedKeysRef.current.add(completionKey(req.id, req.revision, req.origin, req.text));
      const playingReq: PlaybackRequest = { ...startingReq, state: "playing", autoplayBlocked: false };
      updateActive(playingReq);
      logEvent({
        timestamp: new Date().toISOString(),
        event: "playback_started",
        id: req.id,
        revision: req.revision,
        origin: req.origin,
        state: "playing",
        attempt: req.attempts,
        generation: gen,
        detail: fallback ? "browser_fallback" : "browser",
      });
      onStarted?.();
    };
    utterance.onend = () => {
      if (settled || generationRef.current !== gen) return;
      settled = true;
      cleanup();
      completedKeysRef.current.add(completionKey(req.id, req.revision, req.origin, req.text));
      const completedReq: PlaybackRequest = { ...startingReq, state: "completed" };
      updateActive(completedReq);
      logEvent({
        timestamp: new Date().toISOString(),
        event: "playback_completed",
        id: req.id,
        revision: req.revision,
        origin: req.origin,
        state: "completed",
        attempt: req.attempts,
        generation: gen,
      });
      onCompleted?.();
    };
    utterance.onerror = event => {
      if (settled || generationRef.current !== gen) return;
      settled = true;
      cleanup();
      const errCode = (event as SpeechSynthesisErrorEvent | undefined)?.error ?? "";
      const autoplay = errCode === "not-allowed";
      logEvent({
        timestamp: new Date().toISOString(),
        event: autoplay ? "playback_autoplay_blocked" : "playback_failed",
        id: req.id,
        revision: req.revision,
        origin: req.origin,
        state: "failed",
        attempt: req.attempts,
        generation: gen,
        detail: errCode || "browser_onerror",
      });

      const cfg = (window as Window & { __briefreadySpeechConfig?: TestSpeechConfig }).__briefreadySpeechConfig;
      const retryDelayMs = cfg?.retryDelayMs ?? 120;
      if (!autoplay && !started && !fallback && req.attempts === 1) {
        updateActive({ ...startingReq, state: "initializing" });
        window.setTimeout(() => {
          if (generationRef.current === gen && !mutedRef.current && !isMicCapturing() && !isAudioPlaying()) {
            logEvent({
              timestamp: new Date().toISOString(),
              event: "playback_retry",
              id: req.id,
              revision: req.revision,
              origin: req.origin,
              state: "initializing",
              attempt: 2,
              generation: gen,
              detail: "browser_retry",
            });
            runBrowserSynthesis({ ...req, attempts: 2 }, gen, startupTimeoutMs, false, onStarted, onCompleted);
          }
        }, retryDelayMs);
        return;
      }

      const failedReq: PlaybackRequest = { ...startingReq, state: "failed", autoplayBlocked: autoplay };
      updateActive(failedReq);
      setMessage(autoplay
        ? "Browser autoplay blocked playback. Click Play aloud to listen."
        : "Playback didn’t start. Click Read question aloud to try again.");
    };

    try {
      window.speechSynthesis.cancel();
      window.speechSynthesis.speak(utterance);
    } catch {
      if (!settled && generationRef.current === gen) {
        settled = true;
        cleanup();
        updateActive({ ...startingReq, state: "failed" });
        setMessage("Playback is unavailable. The text is visible above.");
      }
    }
  }, [browserSupported, updateActive]);

  const speak = useCallback((options: SpeakOptions) => {
    const cleanText = options.text.trim();
    if (!cleanText || !supported || mutedRef.current) return;
    if (options.auto && isMicCapturing()) return;

    const key = completionKey(options.id, options.revision, options.origin, cleanText);
    const current = activeMetaRef.current;
    if (options.auto) {
      if (completedKeysRef.current.has(key)) return;
      if (current && current.id === options.id && current.revision === options.revision
          && current.origin === options.origin && ["pending", "initializing", "starting", "playing"].includes(current.state)) {
        return;
      }
    }

    lastOptionsRef.current = { ...options, text: cleanText };
    activeCancelRef.current?.();
    activeCancelRef.current = undefined;

    const gen = ++generationRef.current;
    const cfg = (window as Window & { __briefreadySpeechConfig?: TestSpeechConfig }).__briefreadySpeechConfig;
    const startupTimeoutMs = cfg?.startupTimeoutMs ?? 8000;
    const retryDelayMs = cfg?.retryDelayMs ?? 120;
    const baseReq: PlaybackRequest = {
      id: options.id,
      revision: options.revision,
      origin: options.origin,
      text: cleanText,
      state: "pending",
      attempts: 0,
      generation: gen,
    };
    setMessage("");
    updateActive(baseReq);
    logEvent({
      timestamp: new Date().toISOString(),
      event: "playback_requested",
      id: options.id,
      revision: options.revision,
      origin: options.origin,
      state: "pending",
      attempt: 0,
      generation: gen,
    });

    const currentAccess = accessRef.current;
    if (!currentAccess) {
      runBrowserSynthesis({ ...baseReq, attempts: 1 }, gen, startupTimeoutMs, false, options.onStarted, options.onCompleted);
      return;
    }

    const attemptAzure = (attempt: number) => {
      if (generationRef.current !== gen || mutedRef.current) return;
      const controller = new AbortController();
      const release = ownAudio(() => controller.abort("superseded"), true);
      activeCancelRef.current = () => { controller.abort("cancelled"); release(); };

      const initReq: PlaybackRequest = { ...baseReq, state: "initializing", attempts: attempt };
      updateActive(initReq);
      logEvent({
        timestamp: new Date().toISOString(),
        event: attempt > 1 ? "playback_retry" : "playback_initializing",
        id: options.id,
        revision: options.revision,
        origin: options.origin,
        state: "initializing",
        attempt,
        generation: gen,
      });

      let started = false;
      void import("./managed-speech").then(({ playManagedSpeech }) => playManagedSpeech(
        currentAccess,
        cleanText,
        controller.signal,
        () => {
          if (controller.signal.aborted || generationRef.current !== gen) return;
          started = true;
          completedKeysRef.current.add(key);
          const playingReq: PlaybackRequest = { ...initReq, state: "playing", autoplayBlocked: false };
          updateActive(playingReq);
          logEvent({
            timestamp: new Date().toISOString(),
            event: "playback_started",
            id: options.id,
            revision: options.revision,
            origin: options.origin,
            state: "playing",
            attempt,
            generation: gen,
            detail: "azure",
          });
          options.onStarted?.();
        },
        startupTimeoutMs,
      )).then(() => {
        release();
        if (activeCancelRef.current) activeCancelRef.current = undefined;
        if (controller.signal.aborted || generationRef.current !== gen) return;
        completedKeysRef.current.add(key);
        updateActive({ ...initReq, state: "completed" });
        logEvent({
          timestamp: new Date().toISOString(),
          event: "playback_completed",
          id: options.id,
          revision: options.revision,
          origin: options.origin,
          state: "completed",
          attempt,
          generation: gen,
        });
        options.onCompleted?.();
      }, error => {
        release();
        if (activeCancelRef.current) activeCancelRef.current = undefined;
        if (controller.signal.aborted || generationRef.current !== gen) return;

        if (error instanceof AutoplayBlockedError) {
          updateActive({ ...initReq, state: "failed", autoplayBlocked: true });
          setMessage("Browser autoplay blocked audio. Click Play aloud to listen.");
          logEvent({
            timestamp: new Date().toISOString(),
            event: "playback_autoplay_blocked",
            id: options.id,
            revision: options.revision,
            origin: options.origin,
            state: "failed",
            attempt,
            generation: gen,
            detail: error.message,
          });
          return;
        }

        logEvent({
          timestamp: new Date().toISOString(),
          event: "playback_failed",
          id: options.id,
          revision: options.revision,
          origin: options.origin,
          state: "failed",
          attempt,
          generation: gen,
          detail: error instanceof Error ? error.message : "azure_error",
        });

        if (!started && attempt === 1) {
          window.setTimeout(() => {
            if (generationRef.current === gen && !mutedRef.current && !isMicCapturing() && !isAudioPlaying()) {
              attemptAzure(2);
            }
          }, retryDelayMs);
          return;
        }

        if (!started && browserSupported) {
          logEvent({
            timestamp: new Date().toISOString(),
            event: "playback_fallback",
            id: options.id,
            revision: options.revision,
            origin: options.origin,
            state: "starting",
            attempt,
            generation: gen,
            detail: "azure_to_browser",
          });
          runBrowserSynthesis({ ...initReq, attempts: attempt }, gen, startupTimeoutMs, true, options.onStarted, options.onCompleted);
          return;
        }

        updateActive({ ...initReq, state: "failed" });
        setMessage("Audio playback was interrupted. Click Read question aloud to try again.");
      });
    };

    attemptAzure(1);
  }, [browserSupported, runBrowserSynthesis, supported, updateActive]);

  const replay = useCallback(() => {
    const last = lastOptionsRef.current;
    if (!last) return;
    unlockPlaybackSession();
    speak({ ...last, auto: false });
  }, [speak]);

  const state: PlaybackState | "idle" = activeRequest?.state ?? "idle";
  const speaking = state === "pending" || state === "initializing" || state === "starting" || state === "playing";
  const playing = state === "playing";
  const autoplayBlocked = Boolean(activeRequest?.autoplayBlocked);

  const value = useMemo<SpeechControllerContextValue>(() => ({
    supported,
    speaking,
    playing,
    autoplayBlocked,
    state,
    message,
    activeRequest,
    reportDisplayed,
    speak,
    replay,
    stop,
    hasSpoken,
  }), [supported, speaking, playing, autoplayBlocked, state, message, activeRequest, reportDisplayed, speak, replay, stop, hasSpoken]);

  return <SpeechAccess.Provider value={access}>
    <SpeechControllerContext.Provider value={value}>{children}</SpeechControllerContext.Provider>
  </SpeechAccess.Provider>;
}

export function useSpeechController(): SpeechControllerContextValue {
  const ctx = useContext(SpeechControllerContext);
  if (!ctx) {
    throw new Error("useSpeechController must be used inside SpeechControllerProvider");
  }
  return ctx;
}
