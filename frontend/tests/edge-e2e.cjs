/**
 * Real headless Microsoft Edge E2E test using Chrome DevTools Protocol over native WebSocket.
 * Tests: centralized SpeechController, auto-playback across question origins, failed playback retry
 * recovery, autoplay blocked manual control, Mute toggle, streaming transcription, direct second-person
 * doubt answers, central acknowledgement, in-gap clarification during run_simulation, unified active
 * question, client UI cleanup, and noticeable recommendation cards.
 */
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { createServer } = require("node:http");
const { readFile } = require("node:fs/promises");
const { extname, join } = require("node:path");
const { existsSync, mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");

const EDGE_PATHS = [
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
];

const MIME_TYPES = {
  ".html": "text/html",
  ".js": "application/javascript",
  ".css": "text/css",
  ".png": "image/png",
  ".webp": "image/webp",
  ".ttf": "font/ttf",
  ".svg": "image/svg+xml",
};

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.sessionId = undefined;
    this.pending = new Map();
    this.handlers = new Map();
    ws.addEventListener("message", event => {
      const msg = JSON.parse(event.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
      } else if (msg.method && this.handlers.has(msg.method)) {
        for (const fn of this.handlers.get(msg.method)) fn(msg.params);
      }
    });
  }
  send(method, params = {}, sessionId = this.sessionId) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout on ${method}`));
      }, 6000);
      this.pending.set(id, {
        resolve: val => { clearTimeout(timer); resolve(val); },
        reject: err => { clearTimeout(timer); reject(err); },
      });
      this.ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    });
  }
  on(method, fn) {
    if (!this.handlers.has(method)) this.handlers.set(method, []);
    this.handlers.get(method).push(fn);
  }
  async eval(expression) {
    const res = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error(res.exceptionDetails.text + ": " + JSON.stringify(res.exceptionDetails.exception));
    }
    return res.result?.value;
  }
}

async function waitFor(cdp, jsCondition, label, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const val = await cdp.eval(jsCondition);
    if (val) return val;
    await new Promise(r => setTimeout(r, 80));
  }
  const bodyDump = await cdp.eval(`document.body.innerText`).catch(() => "");
  throw new Error(`Timed out waiting for: ${label}\n--- PAGE BODY ---\n${bodyDump}`);
}

async function launchEdge() {
  const edgeExe = EDGE_PATHS.find(p => existsSync(p));
  assert.ok(edgeExe, "Microsoft Edge executable must exist on host");
  const userDataDir = mkdtempSync(join(tmpdir(), "briefready-edge-"));
  const proc = spawn(edgeExe, [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    `--user-data-dir=${userDataDir}`,
    "--remote-debugging-port=0",
    "about:blank",
  ], { stdio: ["ignore", "pipe", "pipe"] });

  const wsUrl = await new Promise((resolve, reject) => {
    const stderrBuf = [];
    const timer = setTimeout(() => reject(new Error("Timed out launching Edge DevTools: " + stderrBuf.join(""))), 8000);
    const onData = chunk => {
      const s = String(chunk);
      stderrBuf.push(s);
      const m = s.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (m) {
        clearTimeout(timer);
        resolve(m[1]);
      }
    };
    proc.stdout.on("data", onData);
    proc.stderr.on("data", onData);
    proc.on("exit", code => reject(new Error(`Edge exited early with ${code}: ${stderrBuf.join("")}`)));
  });

  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Timed out opening browserWs")), 5000);
    ws.addEventListener("open", () => { clearTimeout(timer); resolve(); });
    ws.addEventListener("error", e => { clearTimeout(timer); reject(new Error(`browserWs error: ${e.message ?? e}`)); });
  });
  const cdp = new CDP(ws);
  const { targetInfos } = await cdp.send("Target.getTargets", {}, null);
  const pageTarget = targetInfos.find(t => t.type === "page") ?? targetInfos[0];
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId: pageTarget.targetId, flatten: true }, null);
  cdp.sessionId = sessionId;
  await cdp.send("Page.enable");
  await cdp.send("Runtime.enable");
  await cdp.send("Fetch.enable", { patterns: [{ urlPattern: "*api/*" }] });

  return {
    cdp,
    async navigate(targetUrl) {
      await cdp.send("Page.navigate", { url: targetUrl });
    },
    async close() {
      ws.close();
      proc.kill();
      await new Promise(r => setTimeout(r, 200));
      try { rmSync(userDataDir, { recursive: true, force: true }); } catch {}
    },
  };
}

async function setAnswerText(cdp, answer) {
  await cdp.eval(`(() => {
    if (!document.querySelector('textarea[aria-label="Your answer"]')) {
      const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Type instead');
      btn?.click();
    }
  })()`);
  await waitFor(cdp, `Boolean(document.querySelector('textarea[aria-label="Your answer"]'))`, "Answer textarea");
  await cdp.eval(`(() => {
    const ta = document.querySelector('textarea[aria-label="Your answer"]');
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(ta, ${JSON.stringify(answer)});
    ta.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await waitFor(cdp, `Boolean(Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')))`, "Send answer button");
}

async function runJourney() {
  const distDir = join(__dirname, "../dist");
  const server = createServer(async (req, res) => {
    const path = new URL(req.url, "http://127.0.0.1").pathname;
    const file = join(distDir, path === "/" ? "index.html" : path);
    try {
      res.setHeader("Content-Type", MIME_TYPES[extname(file)] ?? "application/octet-stream");
      res.end(await readFile(file));
    } catch {
      res.writeHead(404).end();
    }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;

  const { cdp, navigate, close } = await launchEdge();
  const pageErrors = [];
  cdp.on("Runtime.exceptionThrown", params => pageErrors.push(params.exceptionDetails?.text ?? "Exception"));

  // step: 0 = Primary Q1, 1 = Primary Q2 (+ doubt + mute check), 2 = run_simulation (+ in-gap clarification),
  // 3 = Freelancer Secondary Q3 (autoplayBlocked + streaming STT), 4 = Recommendations, 5 = Brief ready
  let step = 0;
  let inGapAnswered = false;
  let releaseAdvance = null;
  let inGapShown = false;
  let savedRecommendations = null;
  let savedTurns = [];

  const questions = {
    0: { id: "q-primary-1", prompt: "What can customers book or purchase?", phase: "primary", doubt: false },
    1: { id: "q-primary-2", prompt: "Which payment methods do you want to support?", phase: "primary", doubt: false },
    3: { id: "q-sec-3", prompt: "Should customers be able to cancel or reschedule a design consultation?", phase: "secondary", doubt: true },
  };
  const directExplanation =
    "For ready-made furniture, UPI handles fast everyday payments while cards suit larger purchases. Net banking works well for high-value interior design milestones, so offering all three covers your customers well.";

  cdp.on("Fetch.requestPaused", async ({ requestId, request }) => {
    const url = new URL(request.url);
    const json = (obj, status = 200) => {
      const encoded = Buffer.from(JSON.stringify(obj)).toString("base64");
      return cdp.send("Fetch.fulfillRequest", {
        requestId,
        responseCode: status,
        responseHeaders: [{ name: "Content-Type", value: "application/json" }],
        body: encoded,
      });
    };
    if (url.pathname === "/api/auth/login") {
      return json({
        access_token: "fixture-jwt",
        expires_in: 3600,
        account: { id: "fixture-acct", username: "fixture", role: "user" },
      });
    }
    const path = url.pathname.replace("/api/projects/fixture", "");
    const body = request.postData ? JSON.parse(request.postData) : null;

    const nextAction =
      step < 2 ? "answer_primary"
        : step === 2 ? "run_simulation"
          : step === 3 ? "answer_secondary"
            : step === 4 ? "review_recommendations"
              : "complete";
    const version = step + 1;

    if (path === "") return json({ raw_request: "SpaceCraft interiors website.", version, secondary_stopped: false });
    if (path === "/requirements") return json([]);
    if (path === "/questions") {
      const active = questions[step];
      return json(active ? [{
        id: active.id,
        prompt: active.prompt,
        phase: active.phase,
        state: "open",
        owner: "client",
        answer: null,
        form: { kind: "long_text", options: [], allow_other: false, help_text: null, visual_key: null },
        planning: active.doubt ? { workflow_doubt_id: "wd-3" } : {},
      }] : []);
    }
    if (path === "/workflow") {
      return json({
        project_version: version,
        intelligence_upgrade: true,
        notes: [],
        unresolved_count: 0,
        next_action: nextAction,
        recommendations: step === 4 ? [{
          decision_id: "site_pages",
          label: "Website pages",
          wording: "Include Home, Catalogue, Customized Enquiry, and Contact pages.",
          rationale: "Matches furniture sales and design consultation enquiries.",
        }] : [],
      });
    }
    if (path.endsWith("/main-intent")) {
      return json({
        project_version: version,
        kind: body.transcript.includes("?") || body.transcript.includes("preferable") ? "question" : "answer",
      });
    }
    if (path.endsWith("/review-doubt")) {
      if (step === 2 && !inGapShown && !inGapAnswered) {
        inGapShown = true;
        return json({ id: "in-gap-1", project_version: version, prompt: "Do you handle weekend events?" });
      }
      return json(null);
    }
    if (path.includes("/review-doubt/in-gap-1/")) {
      if (path.endsWith("/answer")) {
        inGapAnswered = true;
        if (releaseAdvance) { releaseAdvance(); releaseAdvance = null; }
      }
      return json({ project_version: version, status: "ok" });
    }
    if (path.includes("/doubts/")) {
      return json({
        project_version: version,
        question_id: questions[3].id,
        doubt_id: "wd-3",
        prompt: questions[3].prompt,
        form: { kind: "long_text", options: [], allow_other: false, help_text: null, visual_key: null },
      });
    }
    if (path.endsWith("/turns")) {
      const turn = {
        id: "turn-doubt-1",
        client_turn_id: body.client_turn_id,
        original_text: body.original_text,
        reviewed_text: body.reviewed_text,
        question_id: body.question_id,
        reply_revision: version,
        status: "ready",
        retry_allowed: false,
        reply: directExplanation,
        candidates: [],
      };
      savedTurns = [turn];
      return json({ project_version: version, turn });
    }
    if (path.startsWith("/conversation/")) {
      const qFilter = url.searchParams.get("question_id");
      return json({
        project_version: version,
        turns: qFilter ? savedTurns.filter(t => t.question_id === qFilter) : savedTurns,
      });
    }
    if (path.endsWith("/answers")) {
      step++;
      const afterAction = step < 2 ? "answer_primary" : step === 2 ? "run_simulation" : step === 3 ? "answer_secondary" : "review_recommendations";
      return json({
        workflow: {
          project_version: step + 1,
          intelligence_upgrade: true,
          notes: [],
          unresolved_count: 0,
          next_action: afterAction,
        },
      });
    }
    if (path === "/workflow/advance") {
      if (step === 2 && !inGapAnswered) {
        await new Promise(resolve => { releaseAdvance = resolve; setTimeout(resolve, 6000); });
      }
      if (step === 2) step = 3;
      return json({
        project_version: step + 1,
        next_action: step === 3 ? "answer_secondary" : step === 4 ? "review_recommendations" : "complete",
        notes: [],
        unresolved_count: 0,
      });
    }
    if (path === "/recommendations") {
      savedRecommendations = body;
      step = 5;
      return json({ project_version: 6 });
    }
    if (path === "/brief") {
      if (step < 5) return json({ detail: "Not ready" }, 404);
      return json({
        id: "b-1",
        version: 1,
        origin: "generated",
        review_status: "finalized_draft",
        incomplete: false,
        validation_status: "validated",
        content_markdown: "# SpaceCraft Brief",
      });
    }
    if (path === "/quality") return json({ detail: "Not ready" }, 404);
    if (path === "/speech/token") return json({ detail: "Speech unavailable" }, 503);
    return json({ detail: "Not mocked: " + path }, 404);
  });

  await cdp.send("Page.addScriptToEvaluateOnNewDocument", {
    source: `
      sessionStorage.setItem("briefready.owner.fixture-acct", JSON.stringify({ project_id: "fixture", owner_token: "fixture" }));
      window.__briefreadySpeechConfig = { startupTimeoutMs: 600, retryDelayMs: 30 };
      window.spokenHistory = [];
      window.__failNextSpeak = 0;
      window.__autoplayBlock = false;
      window.speechSynthesis.speak = function(utterance) {
        if (window.__autoplayBlock) {
          setTimeout(() => utterance.onerror?.({ error: "not-allowed" }), 10);
          return;
        }
        if (window.__failNextSpeak > 0) {
          window.__failNextSpeak--;
          setTimeout(() => utterance.onerror?.({ error: "synthesis-failed" }), 15);
          return;
        }
        window.spokenHistory.push(utterance.text);
        setTimeout(() => { utterance.onstart?.(); }, 10);
        setTimeout(() => { utterance.onend?.(); }, 45);
      };
      window.speechSynthesis.cancel = () => {};
      window.SpeechRecognition = class {
        start() {
          setTimeout(() => {
            this.onresult?.({ resultIndex: 0, results: [{ 0: { transcript: "Customers can reschedule" }, isFinal: false }] });
          }, 25);
          setTimeout(() => {
            this.onresult?.({ resultIndex: 0, results: [{ 0: { transcript: "Customers can reschedule up to 24 hours before consultation." }, isFinal: true }] });
            window.__interimDone = true;
          }, 70);
        }
        stop() { this.onend?.(); }
        abort() { this.onend?.(); }
      };
    `,
  });

  await navigate(base);

  // 0. Hero landing page renders Briefly outside any card, consultant character, copy, and Get Started CTA
  await waitFor(cdp, `document.body.innerText.includes('Your ideas, understood. Your work, done right.')`, "Landing Briefly tagline");
  assert.equal(await cdp.eval(`document.querySelector('.landing-brand .landing-wordmark')?.textContent?.trim()`), "Briefly");
  assert.equal(await cdp.eval(`document.querySelector('.landing-brand')?.closest('.workspace-box')`), null);
  assert.ok(await cdp.eval(`document.body.innerText.includes("Let's build something together.")`));
  assert.ok(await cdp.eval(`document.body.innerText.includes('Converse. Clarify. Create.')`));
  assert.equal(await cdp.eval(`document.documentElement.scrollWidth <= document.documentElement.clientWidth`), true);
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Get Started').click()`);
  await waitFor(cdp, `Boolean(document.querySelector('#invite-username'))`, "Sign-in form");
  await cdp.eval(`(() => {
    const u = document.querySelector('#invite-username');
    const p = document.querySelector('#invite-password');
    const s = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    s.call(u, 'fixture'); u.dispatchEvent(new Event('input', { bubbles: true }));
    s.call(p, 'fixture'); p.dispatchEvent(new Event('input', { bubbles: true }));
  })()`);
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Sign in').click()`);

  // 1. Discovery workspace renders Briefly header lockup AND Primary Q1 auto-speaks!
  await waitFor(cdp, `document.querySelector('h2')?.textContent?.includes('What can customers book or purchase?')`, "Primary Q1 heading");
  assert.equal(await cdp.eval(`document.querySelector('.brand-name')?.textContent?.trim()`), "Briefly");
  assert.ok(await cdp.eval(`document.body.innerText.includes('Your partner in turning ideas into work done right.')`));
  assert.equal(await cdp.eval(`document.documentElement.scrollWidth <= document.documentElement.clientWidth`), true);
  await waitFor(cdp, `window.spokenHistory.includes('What can customers book or purchase?')`, "Primary Q1 auto-spoken");
  const q1Events = await waitFor(cdp, `(window.__briefreadySpeechLog || []).some(e => e.event === 'playback_completed' && e.id === 'q-primary-1') && window.__briefreadySpeechLog.filter(e => e.id === 'q-primary-1')`, "Primary Q1 completed log");
  const q1Names = q1Events.map(e => e.event);
  assert.ok(q1Names.includes("question_displayed"), `Missing question_displayed: ${q1Names}`);
  assert.ok(q1Names.includes("playback_requested"), `Missing playback_requested: ${q1Names}`);
  assert.ok(q1Names.includes("playback_started"), `Missing playback_started: ${q1Names}`);
  assert.ok(q1Names.includes("playback_completed"), `Missing playback_completed: ${q1Names}`);
  assert.equal(q1Names.filter(e => e === "playback_started").length, 1);
  if (process.env.EXPECT_MANAGED_FALLBACK === "1") {
    assert.ok(q1Names.includes("playback_initializing"), `Missing playback_initializing: ${q1Names}`);
    assert.ok(q1Names.includes("playback_failed"), `Missing playback_failed: ${q1Names}`);
    assert.ok(q1Names.includes("playback_retry"), `Missing Azure playback_retry: ${q1Names}`);
    assert.ok(q1Names.includes("playback_fallback"), `Missing azure_to_browser fallback: ${q1Names}`);
    assert.ok(q1Events.some(e => e.detail === "azure_to_browser"), "Missing azure_to_browser detail");
    assert.ok(q1Events.some(e => e.detail === "browser_fallback"), "Missing browser_fallback detail");
  }

  // Confirm zero technical expandable panels ("Possible requirements to review")
  assert.equal(await cdp.eval(`document.body.innerText.includes('Possible requirements to review')`), false);

  // Arm failure on next speak so Primary Q2 exercises failed playback -> retry -> completed!
  if (process.env.EXPECT_MANAGED_FALLBACK !== "1") {
    await cdp.eval(`window.__failNextSpeak = 1`);
  }
  await setAnswerText(cdp, "Ready-made furniture and custom interior design.");
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')).click()`);

  // 2. Primary Q2 fails attempt 1, retries, completes, AND handles a SpaceCraft doubt + Mute toggle!
  await waitFor(cdp, `document.querySelector('h2')?.textContent?.includes('Which payment methods do you want to support?')`, "Primary Q2 heading");
  const q2Events = await waitFor(cdp, `(window.__briefreadySpeechLog || []).some(e => e.event === 'playback_completed' && e.id === 'q-primary-2') && window.__briefreadySpeechLog.filter(e => e.id === 'q-primary-2')`, "Primary Q2 retry completed log");
  const q2Names = q2Events.map(e => e.event);
  if (process.env.EXPECT_MANAGED_FALLBACK !== "1") {
    assert.ok(q2Names.includes("playback_failed"), `Expected initial failure on Q2: ${q2Names}`);
    assert.ok(q2Names.includes("playback_retry"), `Expected retry on Q2: ${q2Names}`);
  }
  assert.ok(q2Names.includes("playback_completed"), `Expected completion after retry on Q2: ${q2Names}`);

  await setAnswerText(cdp, "Which is more preferable in today's market, UPI, cards or net banking?");
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')).click()`);

  // Central Doubt Acknowledgement ("We got your question.") appears centrally with ONLY ONE character instance
  await waitFor(cdp, `document.body.innerText.includes('We got your question.')`, "Doubt acknowledgement overlay");
  const visibleGuides = await cdp.eval(`(() => {
    return Array.from(document.querySelectorAll('img')).filter(img => {
      const style = getComputedStyle(img);
      const pStyle = getComputedStyle(img.parentElement);
      return style.visibility !== 'hidden' && pStyle.visibility !== 'hidden' && img.getBoundingClientRect().width > 0;
    }).length;
  })()`);
  assert.equal(visibleGuides, 1, `Expected 1 visible character, saw ${visibleGuides}`);

  // Direct helpful explanation renders & is spoken aloud without closing Q2!
  await waitFor(cdp, `document.body.innerText.includes('UPI handles fast everyday payments')`, "Direct doubt explanation");
  await waitFor(cdp, `window.spokenHistory.some(t => t.includes('UPI handles fast everyday payments'))`, "Doubt explanation auto-spoken");
  assert.ok(await cdp.eval(`document.querySelector('h2')?.textContent?.includes('Which payment methods do you want to support?')`));

  // Mute / Unmute control verification
  const countBeforeMute = await cdp.eval(`window.spokenHistory.length`);
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Mute audio')).click()`);
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Read question aloud')).click()`);
  await new Promise(r => setTimeout(r, 80));
  assert.equal(await cdp.eval(`window.spokenHistory.length`), countBeforeMute, "Mute must suppress speech playback");
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Unmute audio')).click()`);

  // Answer Q2 -> enters run_simulation, surfaces In-Gap "Quick clarification" seamlessly!
  await setAnswerText(cdp, "UPI, cards, and net banking");
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')).click()`);

  // 3. In-gap Quick clarification during run_simulation!
  await waitFor(cdp, `document.querySelector('h2')?.textContent?.includes('Do you handle weekend events?')`, "In-gap Quick clarification heading");
  assert.ok(await cdp.eval(`document.body.innerText.includes('Quick clarification')`), "Missing Quick clarification label");
  await waitFor(cdp, `window.spokenHistory.includes('Do you handle weekend events?')`, "In-gap Quick clarification auto-spoken");

  await cdp.eval(`window.__autoplayBlock = true`);
  await setAnswerText(cdp, "Yes, weekends are our busiest consultation days.");
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')).click()`);

  // 4. Freelancer follow-up displays "Quick clarification" + handles autoplay block + streaming transcription!
  await waitFor(cdp, `document.querySelector('h2')?.textContent?.includes('Should customers be able to cancel or reschedule')`, "Freelancer Q3 heading");
  await waitFor(cdp, `Array.from(document.querySelectorAll('button')).some(b => b.textContent.includes('Play question aloud'))`, "Autoplay blocked manual button");
  await cdp.eval(`window.__autoplayBlock = false; Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Play question aloud')).click();`);
  await waitFor(cdp, `window.spokenHistory.some(t => t.includes('Should customers be able to cancel'))`, "Q3 manual playback");

  // Stream live voice transcription (interim -> final without duplication!)
  await cdp.eval(`document.querySelector('button.voice-mic').click()`);
  await waitFor(cdp, `Boolean(document.querySelector('.voice-stage[data-state="listening"]'))`, "Listening state");
  await waitFor(cdp, `document.body.innerText.includes('Live transcription')`, "Live transcription caption");
  await waitFor(cdp, `window.__interimDone`, "Final speech recognition arrived");
  await cdp.eval(`document.querySelector('button.voice-mic').click()`);
  const finalVal = await waitFor(cdp, `(() => {
    const v = document.querySelector('textarea[aria-label="Your answer"]')?.value ?? '';
    return v.includes('24 hours before consultation') ? v : false;
  })()`, "Final transcript visible in input box");
  assert.equal(finalVal.match(/Customers can reschedule/g)?.length, 1, `Duplicate phrase in transcript: ${finalVal}`);

  // Submit Q3 -> lands on noticeable Recommendation cards!
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Send answer')).click()`);
  await waitFor(cdp, `document.body.innerText.includes('Suggested improvements')`, "Recommendations UI");
  assert.ok(await cdp.eval(`document.querySelector('.recommendations-shell .rec-choice-btn') !== null`), "Noticeable recommendation choice pill buttons");
  await cdp.eval(`Array.from(document.querySelectorAll('.rec-choice-btn')).find(b => b.textContent.includes('Include as written')).click()`);
  await cdp.eval(`Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Save choices')).click()`);
  await waitFor(cdp, `document.body.innerText.includes('Your brief is ready.')`, "Brief ready screen");

  assert.deepEqual(pageErrors, [], `Browser runtime errors: ${pageErrors}`);
  assert.equal(savedRecommendations.choices[0].action, "accept");

  const fullLog = await cdp.eval(`window.__briefreadySpeechLog`);
  console.log("Edge E2E Passed! Total speech events:", fullLog.length);
  console.log("Sample Q1 normal lifecycle:", JSON.stringify(q1Events));
  console.log("Sample Q2 retry recovery lifecycle:", JSON.stringify(q2Events));
  await close();
  server.close();
}

runJourney().catch(err => {
  console.error(err);
  process.exit(1);
});
