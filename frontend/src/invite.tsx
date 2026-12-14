import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { clearAccountSession, request, startAccountSession } from "./api";
import type { Account, LoginResult } from "./api";
import { stopAudio } from "./audio";
import { Notice } from "./components";
import guide from "./assets/freelancer-cutout.png";

export function InviteGate({ shared, children }: {
  shared: boolean;
  children: (account: Account, logout: () => void, signInCount: number) => ReactNode;
}) {
  const [account, setAccount] = useState<Account | null>(null);
  const [signingIn, setSigningIn] = useState(shared);
  const [expired, setExpired] = useState(false);
  const [signInCount, setSignInCount] = useState(0);

  useEffect(() => {
    const expire = () => {
      stopAudio();
      setExpired(true);
      setSigningIn(true);
    };
    window.addEventListener("briefready:session-ended", expire);
    return () => window.removeEventListener("briefready:session-ended", expire);
  }, []);

  function logout() {
    stopAudio();
    clearAccountSession();
    setAccount(null);
    setExpired(false);
    setSigningIn(shared);
  }

  function accept(result: LoginResult) {
    startAccountSession(result);
    setAccount(result.account);
    setExpired(false);
    setSigningIn(false);
    setSignInCount(count => count + 1);
  }

  return <>
    {account && <div hidden={expired} inert={expired} key={account.id}>
      {children(account, logout, signInCount)}
    </div>}
    {(!account || expired) && <>
      <div className="boutique-scene boutique-scene-hero" aria-hidden="true"/>
      {signingIn ? (
        <main className="invite-auth-page">
          <div className="landing-brand landing-brand-compact">
            <span className="landing-wordmark">Briefly</span>
            <p className="landing-tagline">Your ideas, understood. Your work, done right.</p>
          </div>
          <div className="invite-page">
            <img className="invite-guide" src={guide} alt=""/>
            <section className="workspace-box invite-card stack">
              <h1>{expired ? "Sign in again" : "Sign in to Briefly"}</h1>
              <p>{expired ? "Sign in with the same account to continue with your unsaved input."
                : shared ? "Use your invited account to open this shared brief." : "Use the username and password you were given."}</p>
              <LoginForm onSuccess={accept} allowDemo={!shared && (!expired || account?.role === "demo")} />
              {!expired && !shared && <button type="button" className="quiet" onClick={() => setSigningIn(false)}>Back to landing page</button>}
            </section>
          </div>
        </main>
      ) : (
        <main className="landing-shell">
          <header className="landing-brand">
            <span className="landing-wordmark">Briefly</span>
            <p className="landing-tagline">Your ideas, understood. Your work, done right.</p>
          </header>

          <section className="landing-hero" aria-label="Introduction">
            <div className="landing-consultant">
              <img src={guide} alt="Briefly project partner"/>
            </div>
            <div className="landing-intro">
              <h1>Let&apos;s build something together.</h1>
              <p className="landing-lead">
                Tell me what you envision. I&apos;ll ask the right questions, help you explore the details, and turn our conversation into a clear, actionable project brief.
              </p>
              <div className="landing-cta">
                <button type="button" className="landing-start-btn" onClick={() => setSigningIn(true)}>Get Started</button>
                <p className="landing-motto">Converse. Clarify. Create.</p>
              </div>
            </div>
          </section>
        </main>
      )}
    </>}
  </>;
}

type DemoCredentials = { username: string; password: string };

function LoginForm({ onSuccess, allowDemo }: {
  onSuccess: (result: LoginResult) => void;
  allowDemo: boolean;
}) {
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [demo, setDemo] = useState<DemoCredentials | null>(null);
  const submitting = useRef(false);

  useEffect(() => {
    if (!allowDemo) return;
    const controller = new AbortController();
    void request<DemoCredentials>("/api/auth/demo", { signal: controller.signal }).then(
      credentials => { if (!controller.signal.aborted) setDemo(credentials); },
      () => { /* Private sign-in stays available when the demo is off. */ },
    );
    return () => controller.abort();
  }, [allowDemo]);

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
    {allowDemo && demo && <section className="demo-sign-in stack compact" aria-label="Public demo account">
      <h2>Public demo account</h2>
      <dl>
        <div><dt>Demo username</dt><dd><code>{demo.username}</code></dd></div>
        <div><dt>Demo password</dt><dd><code>{demo.password}</code></dd></div>
      </dl>
      <button type="button" className="quiet" disabled={busy} onClick={() => void signIn(demo)}>Sign in as demo</button>
    </section>}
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
