import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Icon } from "./components";
import shop from "./assets/boutique-pixel.webp";
import guide from "./assets/freelancer-cutout.png";
import demoVideo from "./assets/briefly-demo.mp4";
import demoPoster from "./assets/briefly-demo-poster.webp";
import "./landing.css";

type LandingProps = {
  start: () => void;
};

const playbook = [
  { title: "Describe the project", detail: "Type or speak in your own words. Start with what you want the site to do and who it’s for.", icon: "note" },
  { title: "Work through the details", detail: "Answer questions tailored to your idea. A virtual freelancer checks how the requested features would work in practice.", icon: "question" },
  { title: "Review the brief", detail: "See what’s confirmed, what needs clarification, and what’s missing. Review, edit, and export the brief when you’re ready.", icon: "check" },
] as const;

function RevealHeading({ id, children }: { id: string; children: ReactNode }) {
  return <h2 id={id} className="bl-heading" data-reveal><span className="bl-mask"><span className="bl-line">{children}</span></span></h2>;
}

function PixelMotif({ kind }: { kind: typeof playbook[number]["icon"] }) {
  return <span className={`bl-motif bl-motif-${kind}`} aria-hidden="true">{kind === "question" ? "?" : kind === "check" ? "✓" : "≡"}</span>;
}

const demoSteps = ["Project idea", "Follow-up question", "Freelancer review", "Project brief"] as const;
const bakeryRequest = "I need a website for my bakery where people can see our menu and order custom cakes.";
const bakeryQuestion = "How should customers order a custom cake?";
const bakeryAnswers = [
  {
    label: "Send a request for a quote",
    fact: "Customers submit a cake request for a quote.",
    decision: "Which details are required before you can give a quote?",
    brief: "Collect a cake request so the bakery can follow up with a quote.",
  },
  {
    label: "Order and pay online",
    fact: "Customers order and pay for custom cakes online.",
    decision: "How much lead time is required before a customer can book pickup?",
    brief: "Let customers pay online when they place a custom cake order.",
  },
] as const;

function Walkthrough({ start }: LandingProps) {
  const [step, setStep] = useState(0);
  const [choice, setChoice] = useState(0);
  const answer = bakeryAnswers[choice];

  return <div className="bl-demo">
    <ol className="bl-demo-tabs" aria-label="Walkthrough steps">
      {demoSteps.map((title, index) => <li key={title}>
        <button type="button" aria-current={step === index ? "step" : undefined} onClick={() => setStep(index)}>
          <span className="bl-demo-number" aria-hidden="true">0{index + 1}</span>{title}
        </button>
      </li>)}
    </ol>
    <div className="bl-demo-body">
      <div className="bl-demo-window" aria-label="Example project">
        <div className="bl-window-bar"><span className="bl-window-lights" aria-hidden="true"><i/><i/><i/></span> Maple Street Bakery</div>
        <div className="bl-window-content">
          <p className="sr-only" role="status">Step {step + 1} of {demoSteps.length}. {demoSteps[step]}.</p>
          {step === 0 && <>
            <h3>What are you building?</h3>
            <blockquote>{bakeryRequest}</blockquote>
            <p className="bl-demo-note">The client describes the idea in their own words.</p>
          </>}
          {step === 1 && <fieldset className="bl-demo-options">
            <legend>{bakeryQuestion}</legend>
            {bakeryAnswers.map((item, index) => <label key={item.label}>
              <input type="radio" name="cake-order-example" checked={choice === index} onChange={() => setChoice(index)}/>
              {item.label}
            </label>)}
            <p className="bl-demo-note">Choose an answer to see how it changes the brief.</p>
          </fieldset>}
          {step === 2 && <>
            <h3>What still needs a decision?</h3>
            <div className="bl-evidence-row"><span className="bl-state bl-confirmed">Confirmed</span><div><p>{answer.fact}</p><small>Client chose “{answer.label}”.</small></div></div>
            <div className="bl-evidence-row"><span className="bl-state bl-open">Missing</span><p>{answer.decision}</p></div>
          </>}
          {step === 3 && <>
            <h3>Maple Street Bakery website</h3>
            <p className="bl-brief-label">Agreed scope</p>
            <ul><li>Show the bakery menu on the site.</li><li>{answer.brief}</li></ul>
            <p className="bl-brief-label">To be confirmed</p>
            <p>{answer.decision}</p>
          </>}
        </div>
      </div>
      <div className="bl-demo-actions">
        <button type="button" className="bl-secondary" onClick={() => setStep(step - 1)} disabled={step === 0}>Back</button>
        {step < demoSteps.length - 1
          ? <button type="button" className="bl-primary" onClick={() => setStep(step + 1)}>Next <Icon name="arrow" size={16}/></button>
          : <><button type="button" className="bl-secondary" onClick={() => { setChoice(0); setStep(0); }}>Restart demo</button>
            <button type="button" className="bl-primary" onClick={start}>Start your own brief <Icon name="arrow" size={16}/></button></>}
      </div>
    </div>
  </div>;
}

export function Landing({ start }: LandingProps) {
  const landing = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const container = landing.current;
    if (!container || !("IntersectionObserver" in window) || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          entry.target.classList.add("bl-revealed");
          observer.unobserve(entry.target);
        }
      }
    }, { rootMargin: "0px 0px -10% 0px" });
    container.querySelectorAll("[data-reveal]").forEach(heading => {
      if (heading.getBoundingClientRect().top > window.innerHeight) {
        heading.classList.add("bl-pending");
        observer.observe(heading);
      }
    });
    return () => observer.disconnect();
  }, []);

  return <div className="brief-landing" ref={landing} id="briefly-top">
    <a className="bl-skip" href="#briefly-main">Skip to content</a>
    <header className="bl-nav-wrap">
      <nav className="bl-nav" aria-label="Landing page">
        <a href="#briefly-top" className="bl-brand"><span className="bl-mark" aria-hidden="true">B</span> Briefly</a>
        <div className="bl-nav-links"><a href="#how-it-works">How it works</a><a href="#who-its-for">Who it’s for</a></div>
        <button type="button" className="bl-primary bl-nav-start" onClick={start}>Use Briefly <Icon name="arrow" size={15}/></button>
      </nav>
    </header>
    <main id="briefly-main" tabIndex={-1}>
      <section className="bl-hero" aria-labelledby="briefly-intro">
        <div className="bl-hero-layers" aria-hidden="true"><div className="bl-grid"/><div className="bl-glow"/><div className="bl-sweep"/></div>
        <div className="bl-inner bl-hero-layout">
          <div className="bl-intro">
            <p className="bl-eyebrow bl-hero-eyebrow">For websites &amp; online stores</p>
            <h1 id="briefly-intro"><span className="bl-mask"><span className="bl-line">From first idea</span></span>{" "}
              <span className="bl-mask"><span className="bl-line">to a <span className="bl-stamp">clear brief<span aria-hidden="true">.</span></span></span></span></h1>
            <p className="bl-lead">Tell Briefly what you want to build. Get the right follow-up questions and a project brief your freelancer can work from.</p>
            <div className="bl-hero-actions">
              <button type="button" className="bl-primary" onClick={start}>Get Started <Icon name="arrow" size={17}/></button>
              <a className="bl-secondary" href="#walkthrough">See the walkthrough <span aria-hidden="true">↓</span></a>
            </div>
          </div>
          <div className="bl-scene" aria-hidden="true">
            <div className="bl-scene-frame"><img src={shop} alt="" fetchPriority="high"/></div>
            <img className="bl-scene-guide" src={guide} alt=""/>
            <span className="bl-scene-spark bl-spark-one"/><span className="bl-scene-spark bl-spark-two"/>
          </div>
        </div>
      </section>

      <section id="how-it-works" className="bl-band bl-workflow" aria-labelledby="how-heading">
        <div className="bl-inner">
          <p className="bl-eyebrow">How it works</p>
          <RevealHeading id="how-heading">Make the idea <em>specific.</em></RevealHeading>
          <div className="bl-plays">{playbook.map(item => <article key={item.title} className="bl-play">
            <PixelMotif kind={item.icon}/><h3>{item.title}</h3><p>{item.detail}</p>
          </article>)}</div>
        </div>
      </section>

      <section id="who-its-for" className="bl-band bl-audience" aria-labelledby="audience-heading">
        <div className="bl-inner bl-audience-layout">
          <div><p className="bl-eyebrow">Who it’s for</p><RevealHeading id="audience-heading">Both sides of the <em>brief.</em></RevealHeading></div>
          <div className="bl-audience-roles">
            <article><h3>Business owners</h3><p>Explain what you need for your website or shop in plain language, even if you’ve never commissioned one before.</p></article>
            <article><h3>Freelancers</h3><p>Start discovery with a record of what the client asked for and which decisions still need a conversation.</p></article>
          </div>
        </div>
      </section>

      <section className="bl-band bl-impact" id="why-it-matters" aria-labelledby="impact-heading">
        <div className="bl-inner bl-impact-layout">
          <div><p className="bl-eyebrow">Why it matters</p><RevealHeading id="impact-heading">Catch the gaps <em>before the build.</em></RevealHeading></div>
          <p>Agree on what’s in scope early, keep open decisions visible, and give your freelancer a clearer starting point for estimates and handoff.</p>
        </div>
      </section>

      <section className="bl-band bl-tour" id="walkthrough" aria-labelledby="tour-heading">
        <div className="bl-inner">
          <p className="bl-eyebrow">Product walkthrough</p>
          <RevealHeading id="tour-heading">See Briefly <em>in action.</em></RevealHeading>
          <figure className="bl-demo-recording">
            <video controls playsInline preload="none" poster={demoPoster} src={demoVideo}
              aria-label="Briefly product demo" aria-describedby="demo-description"/>
            <figcaption id="demo-description">40 seconds from the first request to follow-up questions, a reviewed brief, and version history.</figcaption>
          </figure>
          <h3 className="bl-tour-example-heading">Try a sample brief</h3>
          <p className="bl-tour-intro">Follow a fictional bakery project from the first request to a brief you could hand off.</p>
          <Walkthrough start={start}/>
        </div>
      </section>
    </main>
    <footer className="bl-footer"><div className="bl-inner bl-footer-inner">
      <a href="#briefly-top" className="bl-brand"><span className="bl-mark" aria-hidden="true">B</span> Briefly</a>
      <a href="#briefly-top">Back to top <span aria-hidden="true">↑</span></a>
      <button type="button" className="bl-primary" onClick={start}>Use Briefly <Icon name="arrow" size={16}/></button>
    </div></footer>
  </div>;
}
