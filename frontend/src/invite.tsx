import { useEffect, useRef, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { clearAccountSession, request, startAccountSession } from "./api";
import type { Account, LoginResult } from "./api";
import { stopAudio } from "./audio";
import { Icon, Notice } from "./components";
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
      <div className="boutique-scene" aria-hidden="true"/>
      <main className="invite-page">
        <img className="invite-guide" src={guide} alt=""/>
        <section className="workspace-box invite-card stack">
          <span className="brand"><span className="brand-mark"><Icon name="file" size={18}/></span>BriefReady</span>
          {signingIn ? <>
            <h1>{expired ? "Sign in again" : "Sign in to BriefReady"}</h1>
            <p>{expired ? "Sign in with the same account to continue with your unsaved input."
              : shared ? "Use your invited account to open this shared brief." : "Use the username and password you were given."}</p>
            <LoginForm onSuccess={accept} />
            {!expired && !shared && <button type="button" className="quiet" onClick={() => setSigningIn(false)}>Back to landing page</button>}
          </> : <>
            <h1>A clearer brief for your website project.</h1>
            <p>Describe what you need, answer focused questions, and review a brief grounded in your requirements.</p>
            <div className="actions"><button type="button" className="primary" onClick={() => setSigningIn(true)}>Sign in</button></div>
          </>}
        </section>
      </main>
    </>}
  </>;
}

function LoginForm({ onSuccess }: { onSuccess: (result: LoginResult) => void }) {
  const [visible, setVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submitting = useRef(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting.current) return;
    const form = new FormData(event.currentTarget);
    submitting.current = true;
    setBusy(true);
    setError("");
    try {
      onSuccess(await request<LoginResult>("/api/auth/login", {
        method: "POST", body: { username: form.get("username"), password: form.get("password") },
      }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Sign-in is temporarily unavailable.");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  return <form className="stack compact" onSubmit={event => void submit(event)} aria-busy={busy}>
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
