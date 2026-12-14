import { projectApi } from "./api";
import type { Access } from "./api";
import { AutoplayBlockedError, meterMicrophone } from "./audio";

type Credential = { token: string; region: string; reuse_for_seconds: number };
const credentials = new WeakMap<Access, { grant: Credential; expires: number }>();

async function credential(access: Access, signal: AbortSignal) {
  const cached = credentials.get(access);
  if (cached && cached.expires > performance.now()) return cached.grant;
  const requested = performance.now();
  const grant = await projectApi(access)<Credential>("/speech/token", { method: "POST", signal });
  signal.throwIfAborted();
  if (!grant.token || !grant.region || grant.reuse_for_seconds <= 0) throw new Error("Invalid speech credential");
  credentials.set(access, { grant, expires: requested + grant.reuse_for_seconds * 1000 });
  return grant;
}

async function setup(access: Access, signal: AbortSignal) {
  signal.throwIfAborted();
  const [sdk, grant] = await Promise.all([import("microsoft-cognitiveservices-speech-sdk"), credential(access, signal)]);
  signal.throwIfAborted();
  sdk.SpeechRecognizer.enableTelemetry(false);
  return { sdk, config: sdk.SpeechConfig.fromAuthorizationToken(grant.token, grant.region) };
}

export async function startManagedRecognition(
  access: Access, signal: AbortSignal, onText: (text: string) => void,
  onFinish: (failed: boolean) => void,
  visual?: { interim: (text: string) => void; level: (level: number) => void },
): Promise<() => void> {
  const { sdk, config } = await setup(access, signal);
  let stream: MediaStream | undefined;
  let input: InstanceType<typeof sdk.AudioConfig> | undefined;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    signal.throwIfAborted();
    config.speechRecognitionLanguage = navigator.language || "en-US";
    const audio = input = sdk.AudioConfig.fromStreamInput(stream);
    const recognizer = new sdk.SpeechRecognizer(config, audio);
    const tracks = stream.getTracks();
    let stopMeter: (() => void) | undefined;
    if (visual) {
      try { stopMeter = meterMicrophone(stream, visual.level); } catch { /* Recognition can run without the meter. */ }
      recognizer.recognizing = (_sender, event) => {
        if (!finished) visual.interim(event.result.text);
      };
    }
    let finished = false;
    let stopping = false;
    let stopTimer: number | undefined;
    const startupTimer = window.setTimeout(() => complete(true), 10_000);
    const turnTimer = window.setTimeout(stop, 90_000);

    function close() {
      if (finished) return;
      finished = true;
      window.clearTimeout(turnTimer);
      window.clearTimeout(stopTimer);
      window.clearTimeout(startupTimer);
      signal.removeEventListener("abort", close);
      stopMeter?.();
      tracks.forEach(track => track.stop());
      recognizer.close();
      audio.close();
      config.close();
    }
    function complete(failed = false) {
      if (finished) return;
      close();
      onFinish(failed);
    }
    function stop() {
      if (finished || stopping) return;
      stopping = true;
      stopTimer = window.setTimeout(() => complete(), 2000);
      try { recognizer.stopContinuousRecognitionAsync(() => complete(), () => complete(true)); }
      catch { complete(true); }
    }

    signal.addEventListener("abort", close, { once: true });
    recognizer.recognized = (_sender, event) => {
      if (!finished && event.result.reason === sdk.ResultReason.RecognizedSpeech) {
        visual?.interim("");
        onText(event.result.text);
      }
    };
    recognizer.sessionStopped = () => complete();
    recognizer.canceled = (_sender, event) => complete(event.reason === sdk.CancellationReason.Error);
    try { recognizer.startContinuousRecognitionAsync(() => window.clearTimeout(startupTimer), () => complete(true)); }
    catch { complete(true); }
    return stop;
  } catch (error) {
    stream?.getTracks().forEach(track => track.stop());
    input?.close();
    config.close();
    throw error;
  }
}

export async function playManagedSpeech(
  access: Access,
  text: string,
  signal: AbortSignal,
  onPlaying: () => void,
  startupTimeoutMs = 12_000,
): Promise<void> {
  if (text.length > 2400) throw new Error("Speech text exceeds the managed playback limit");
  const { sdk, config } = await setup(access, signal);
  config.speechSynthesisLanguage = navigator.language || "en-US";
  config.speechSynthesisOutputFormat = sdk.SpeechSynthesisOutputFormat.Riff24Khz16BitMonoPcm;
  let synthesizer: InstanceType<typeof sdk.SpeechSynthesizer> | undefined;
  let player: HTMLAudioElement | undefined;
  let url: string | undefined;
  try {
    synthesizer = new sdk.SpeechSynthesizer(config, null);
    const synth = synthesizer;
    const bytes = await new Promise<ArrayBuffer>((resolve, reject) => {
      const timeout = window.setTimeout(() => { done(); reject(new Error("Speech synthesis timed out")); }, startupTimeoutMs);
      function done() {
        window.clearTimeout(timeout);
        signal.removeEventListener("abort", cancel);
      }
      function cancel() { done(); reject(signal.reason); }
      signal.addEventListener("abort", cancel, { once: true });
      try {
        synth.speakTextAsync(text, result => {
          done();
          if (result.reason === sdk.ResultReason.SynthesizingAudioCompleted) resolve(result.audioData);
          else reject(new Error("Speech synthesis failed"));
        }, () => { done(); reject(new Error("Speech synthesis failed")); });
      } catch (error) { done(); reject(error); }
    });
    signal.throwIfAborted();
    url = URL.createObjectURL(new Blob([bytes], { type: "audio/wav" }));
    player = new Audio(url);
    const output = player;
    await new Promise<void>((resolve, reject) => {
      let started = false;
      const startWatchdog = window.setTimeout(() => {
        if (!started) {
          output.pause();
          done();
          reject(new Error("Speech playback startup timed out"));
        }
      }, startupTimeoutMs);
      const maxDurationTimeout = window.setTimeout(fail, 120_000);
      function done() {
        window.clearTimeout(startWatchdog);
        window.clearTimeout(maxDurationTimeout);
        signal.removeEventListener("abort", cancel);
        output.onended = output.onerror = null;
      }
      function cancel() { output.pause(); done(); reject(signal.reason); }
      function fail() { done(); reject(new Error("Speech playback failed")); }
      signal.addEventListener("abort", cancel, { once: true });
      output.onended = () => { done(); resolve(); };
      output.onerror = fail;
      void output.play().then(() => {
        started = true;
        window.clearTimeout(startWatchdog);
        if (!signal.aborted) onPlaying();
      }, error => {
        done();
        const blocked = error && typeof error === "object" && "name" in error && error.name === "NotAllowedError";
        reject(blocked ? new AutoplayBlockedError() : new Error("Speech playback failed"));
      });
    });
  } finally {
    player?.pause();
    if (url) URL.revokeObjectURL(url);
    synthesizer?.close();
    config.close();
  }
}
