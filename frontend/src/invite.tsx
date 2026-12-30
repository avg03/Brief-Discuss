import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { ApiError, clearAccountSession, request, startAccountSession } from "./api";
import type { Account, LoginResult, TrialStatus } from "./api";
import { stopAudio } from "./audio";
import { Notice } from "./components";
import { Landing } from "./landing";
import guide from "./assets/freelancer-cutout.png";

export function PublicEntry({ workspace }: {
  workspace: (trial: TrialStatus | null, leave: () => void) => ReactNode;
}) {
  const [trial, setTrial] = useState<TrialStatus | null>(null);
  const [inWorkspace, setInWorkspace] = useState(false);

  useLayoutEffect(() => {
    if (location.hash && inWorkspace) history.replaceState(history.state, "", location.pathname + location.search);
    if (!inWorkspace) return;
    const scrollToStart = () => window.scrollTo({ top: 0, left: 0, behavior: "instant" });
    scrollToStart();
    document.getElementById("main")?.focus({ preventScroll: true });
    const frame = requestAnimationFrame(scrollToStart);
    return () => cancelAnimationFrame(frame);
  }, [inWorkspace]);

  useEffect(() => {
    if (!inWorkspace) return;
    const controller = new AbortController();
    request<TrialStatus>("/api/auth/public-trial", { signal: controller.signal }).then(setTrial, error => {
      if (!controller.signal.aborted) {
        setTrial({ state: error instanceof ApiError && error.status === 404 ? "disabled" : "unavailable", retention_hours: null });
      }
    });
    return () => controller.abort();
  }, [inWorkspace]);

  return inWorkspace ? workspace(trial, () => {
    stopAudio();
    setTrial(null);
    setInWorkspace(false);
  }) : <Landing start={() => setInWorkspace(true)}/>;
}

export function InviteGate({ children }: {
  children: (account: Account, logout: () => void, signInCount: number) => ReactNode;
}) {
  const [account, setAccount] = useState<Account | null>(null);
  const [expired, setExpired] = useState(false);
  const [signInCount, setSignInCount] = useState(0);

  useEffect(() => {
    const expire = () => {
      stopAudio();
      setExpired(true);
    };
    window.addEventListener("briefready:session-ended", expire);
    return () => window.removeEventListener("briefready:session-ended", expire);
  }, []);

  function logout() {
    stopAudio();
    clearAccountSession();
    setAccount(null);
    setExpired(false);
  }

  function accept(result: LoginResult) {
    startAccountSession(result);
    setAccount(result.account);
    setExpired(false);
    setSignInCount(count => count + 1);
  }

  return <>
    {account && <div hidden={expired} inert={expired} key={account.id}>
      {children(account, logout, signInCount)}
    </div>}
    {(!account || expired) && (
        <main className="invite-auth-page">
          <div className="boutique-scene boutique-scene-hero" aria-hidden="true"/>
          <div className="landing-brand landing-brand-compact">
            <span className="landing-wordmark">Briefly</span>
            <p className="landing-tagline">Your ideas, understood. Your work, done right.</p>
          </div>
          <div className="invite-page">
            <img className="invite-guide" src={guide} alt=""/>
            <section className="workspace-box invite-card stack">
              <h1>{expired ? "Sign in again" : "Sign in to Briefly"}</h1>
              <p>Use your invited account to open this shared brief.</p>
              <LoginForm onSuccess={accept} />
            </section>
          </div>
        </main>
    )}
  </>;
}

function LoginForm({ onSuccess }: { onSuccess: (result: LoginResult) => void }) {
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submitting = useRef(false);

  async function signIn(body: { username: FormDataEntryValue | null; password: FormDataEntryValue | null }) {
    if (submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setError("");
    try {
      onSuccess(await request<LoginResult>("/api/auth/login", {
        method: "POST", body,
      }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Sign-in is temporarily unavailable.");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void signIn({ username: form.get("username"), password: form.get("password") });
  }

  return <form className="stack compact" onSubmit={submit} aria-busy={busy}>
    <label htmlFor="invite-username">Username</label>
    <input id="invite-username" name="username" autoComplete="username" maxLength={64}
      autoCapitalize="none" spellCheck={false} required autoFocus disabled={busy}/>
    <label htmlFor="invite-password">Password</label>
    <div className="invite-password">
      <input id="invite-password" name="password" type={visible ? "text" : "password"}
        autoComplete="current-password" maxLength={1024} required disabled={busy}/>
      <button type="button" className="quiet" aria-controls="invite-password"
        onClick={() => setVisible(value => !value)}>{visible ? "Hide password" : "Show password"}</button>
    </div>
    <Notice message={error} error />
    <button className="primary" disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
  </form>;
}
