// Run against a conversation-enabled Vite build.
const assert = require("node:assert/strict");
const { randomUUID } = require("node:crypto");
const { createServer } = require("node:http");
const { readFile } = require("node:fs/promises");
const { extname, join } = require("node:path");
function loadPlaywright() {
  try { return require("playwright"); }
  catch (error) {
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    return require("playwright-core");
  }
}
const { chromium } = loadPlaywright();

const types = { ".html": "text/html", ".js": "application/javascript", ".css": "text/css", ".mp4": "video/mp4" };
const questions = [
  { id: "booking", prompt: "How should workshop bookings be confirmed?" },
  { id: "budget", prompt: "What is the project budget?" },
];
const heard = "The project budget is ₹5,000.";
const correction = "85,000";
const explanation = "Booking requests need staff approval before they are confirmed.";
async function visit(browser, base, incomplete) {
  const page = await browser.newPage();
  const browserErrors = [];
  page.on("pageerror", error => browserErrors.push(error.message));
  await page.addInitScript(({ heard }) => {
    window.spoken = [];
    window.managedPlays = 0;
    const audioPlay = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function () {
      return audioPlay.call(this).then(() => { window.managedPlays++; });
    };
    window.speechSynthesis.speak = utterance => {
      window.spoken.push(utterance.text);
      setTimeout(() => { utterance.onstart?.(); utterance.onend?.(); }, 10);
    };
    window.speechSynthesis.cancel = () => {};
    window.SpeechRecognition = class {
      start() {
        setTimeout(() => {
          if (window.fixtureFailSpeech) {
            window.fixtureFailSpeech = false;
            this.onerror?.({ error: "not-allowed" });
            return;
          }
          this.onresult?.({ results: [{ 0: { transcript: heard }, isFinal: true }], resultIndex: 0 });
          window.fixtureSpeechEnded = true;
        }, 40);
      }
      stop() { this.onend?.(); }
      abort() { this.onend?.(); }
    };
  }, { heard });
  let step = 0;
  let recommendation;
  let proposedTurn;
  let pending;
  let coldStart = true;
  let replays = 0;
  await page.route("**/api/auth/public-trial", route => route.fulfill({ json: { state: "open", retention_hours: 24 } }));
  await page.route("**/api/projects", route => route.fulfill({ status: 201, json: { project_id: "fixture", owner_token: "fixture" } }));
  const answers = [];
  const keysByPath = new Map();
  await page.route("**/api/projects/fixture**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/projects/fixture", "");
    const send = (json, status = 200) => route.fulfill({ status, json });
    assert.equal(request.headers().authorization, undefined);
    assert.equal(request.headers()["x-project-token"], "Bearer fixture");
    const version = step + 1;
    if (path === "") return send({ raw_request: "A website for workshop bookings.", version, secondary_stopped: false });
    if (path === "/extract") return send({});
    if (path === "/requirements") {
      if (coldStart) {
        coldStart = false;
        return send({}, 503);
      }
      return send([]);
    }
    if (path === "/questions") return send(step < 2 ? [{
      ...questions[step], phase: incomplete && step === 1 ? "secondary" : "primary",
      state: "open", owner: "client", answer: null,
      pending_answer: pending,
      form: { kind: "long_text", options: [], allow_other: false },
    }] : []);
    if (path === "/workflow") return send({
      project_version: version, intelligence_upgrade: true, notes: [], unresolved_count: incomplete ? 1 : 0,
      next_action: step < 2 ? "answer_primary" : step === 2 ? "review_recommendations" : incomplete ? "review_brief" : "complete",
      recommendations: [{ decision_id: "site_pages", label: "Website pages",
        wording: "Include a Contact page.", rationale: "Visitors can get in touch." }],
    });
    if (path.endsWith("/main-intent")) {
      const text = request.postDataJSON().transcript;
      return send({ project_version: version, kind: text.includes("?") ? "question" : "answer" });
    }
    if (path.endsWith("/turns")) {
      proposedTurn = { ...request.postDataJSON(), id: "doubt", status: "ready",
        reply_revision: version, reply: explanation, candidates: [], retry_allowed: false };
      return send({ project_version: version, turn: proposedTurn });
    }
    if (path.startsWith("/conversation/")) return send({ project_version: version,
      turns: proposedTurn?.question_id === url.searchParams.get("question_id") ? [proposedTurn] : [] });
    if (path.endsWith("/answers")) {
      const body = request.postDataJSON();
      const key = request.headers()["idempotency-key"];
      if (keysByPath.has(path)) {
        assert.equal(key, keysByPath.get(path));
        replays++;
        return send({ duplicate: true });
      }
      if (incomplete && step === 1 && !pending) {
        pending = { raw_text: body.raw_text, voice: body.voice, key };
        return send({ detail: { code: "answer_interpretation_pending", message: "Your answer is saved." } }, 503);
      }
      if (pending) {
        assert.equal(key, pending.key);
        assert.deepEqual(body.voice, pending.voice);
        assert.equal(body.raw_text, pending.raw_text);
        pending = undefined;
      }
      keysByPath.set(path, key);
      answers.push(body);
      step++;
      if (step === 1) return route.abort("connectionreset");
      return send({});
    }
    if (path === "/recommendations") {
      recommendation = request.postDataJSON();
      step++;
      return send({ project_version: step + 1 });
    }
    if (path === "/brief" && step === 3) return send({ id: "snapshot", version: 1, origin: "generated",
      review_status: incomplete ? "unreviewed" : "finalized_draft", incomplete,
      validation_status: incomplete ? "unvalidated_draft" : "validated", content_markdown: "# Workshop brief" });
    if (path === "/brief/pdf") return route.fulfill({ contentType: "application/pdf", body: "%PDF-1.7" });
    return send({ detail: "Unavailable in fixture" }, 404);
  });

  await page.goto(base);
  await page.getByRole("button", { name: "Get Started", exact: true }).click();
  await page.getByRole("button", { name: "Use example" }).click();
  await page.getByRole("button", { name: "Start brief" }).click();
  await page.getByRole("heading", { name: questions[0].prompt }).waitFor();
  await page.waitForFunction(prompt => window.spoken.includes(prompt), questions[0].prompt);
  await page.getByRole("button", { name: "Type instead" }).click();
  await page.getByRole("textbox", { name: "Your answer" }).fill("What does a booking request mean?");
  await page.getByRole("button", { name: "Send answer" }).click();
  await page.getByText("We got your question.", { exact: true }).waitFor();
  await page.getByText(explanation, { exact: true }).waitFor();
  assert.deepEqual(answers, []);
  await page.getByRole("textbox", { name: "Your answer" }).fill("Staff confirm bookings manually.");
  await page.getByRole("button", { name: "Send answer" }).click();
  await page.getByRole("heading", { name: questions[1].prompt }).waitFor();
  await page.waitForFunction(prompt => window.spoken.includes(prompt), questions[1].prompt);
  assert.equal(await page.getByText(explanation, { exact: true }).count(), 0);
  assert.deepEqual(await page.evaluate(prompts => window.spoken.filter(text => prompts.includes(text)),
    questions.map(question => question.prompt)), questions.map(question => question.prompt));

  await page.getByRole("button", { name: "Mute audio" }).click();
  assert.equal(await page.getByRole("button", { name: "Read question aloud" }).isDisabled(), true);
  await page.evaluate(() => { window.fixtureFailSpeech = true; });
  await page.getByRole("button", { name: "Start speaking" }).click();
  await page.getByText("Voice input is unavailable. You can continue by typing.").waitFor();
  await page.getByRole("button", { name: "Start speaking" }).click();
  await page.locator('.voice-stage[data-state="listening"]').waitFor();
  await page.waitForFunction(() => window.fixtureSpeechEnded);
  await page.getByRole("button", { name: "Finish speaking" }).click();
  await page.getByText(heard, { exact: true }).first().waitFor();
  const capturedBudget = page.getByRole("textbox", { name: /budget/i });
  await capturedBudget.fill(correction);
  await page.getByRole("button", { name: "Send answer" }).click();
  if (incomplete) {
    await page.getByRole("button", { name: "Retry saved answer" }).waitFor();
    await page.getByRole("button", { name: "Retry saved answer" }).click();
  }
  await page.getByRole("heading", { name: "Suggested improvements" }).waitFor();
  assert.equal(replays, 1);
  assert.equal(answers[1].voice.recognized_text, heard);
  assert.match(answers[1].raw_text, /85,000/);
  if (incomplete) {
    await page.getByRole("button", { name: "Skip suggestions" }).click();
    await page.getByRole("heading", { name: "Your draft is ready." }).waitFor();
    assert.deepEqual(recommendation.choices, []);
  } else {
    await page.getByRole("combobox", { name: "Your choice" }).selectOption("edit");
    await page.getByRole("textbox", { name: "Wording to include" }).fill("Include a workshop directions page.");
    await page.getByRole("button", { name: "Save choices" }).click();
    await page.getByRole("heading", { name: "Your brief is ready." }).waitFor();
    assert.equal(recommendation.choices[0].wording, "Include a workshop directions page.");
  }
  await page.getByRole("button", { name: "Get brief" }).click();
  await page.getByText("Review and edit brief", { exact: true }).click();
  if (incomplete) assert.equal(await page.getByRole("button", { name: "Finalize draft" }).count(), 0);
  assert.deepEqual(browserErrors, []);
  await page.close();
}

async function visitPublicTrial(browser, base) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const otherPage = await context.newPage();
  const projects = new Map();
  const pauseResponse = { status: 429, json: { detail: {
    code: "trial_budget_exhausted", message: "The public trial budget cannot cover this step.",
  } } };
  let trialState = "open";
  await context.route("**/api/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    assert.equal(request.headers().authorization, undefined);
    if (path === "/api/auth/public-trial") return route.fulfill({ json: { state: trialState, retention_hours: 24 } });
    if (path === "/api/projects") {
      const project_id = randomUUID();
      const owner_token = randomUUID();
      projects.set(project_id, { owner_token, raw_request: request.postDataJSON().raw_request,
        hasDraft: false, canSaveDraft: projects.size === 0 });
      return route.fulfill({ status: 201, json: { project_id, owner_token } });
    }
    const match = /^\/api\/projects\/([^/]+)(.*)$/.exec(path);
    if (!match) return route.fulfill({ status: 404 });
    const project = projects.get(match[1]);
    assert.equal(request.headers()["x-project-token"], `Bearer ${project.owner_token}`);
    switch (match[2]) {
      case "": return route.fulfill({ json: { raw_request: project.raw_request, version: 1 } });
      case "/workflow": return route.fulfill({ json: { next_action: project.hasDraft ? "run_quality" : "extract",
        project_version: 1, open_question_ids: [], notes: [] } });
      case "/questions":
      case "/requirements": return route.fulfill({ json: [] });
      case "/extract":
        if (!project.canSaveDraft) return route.fulfill(pauseResponse);
        project.hasDraft = true;
        return route.fulfill({ json: { version: 1 } });
      case "/workflow/advance": return route.fulfill(pauseResponse);
      case "/brief": return project.hasDraft ? route.fulfill({ json: {
        id: "saved-trial-draft", version: 1, content_markdown: "# Saved trial draft", incomplete: true,
        review_status: "draft", validation_status: "unverified",
      } }) : route.fulfill({ status: 404 });
      case "/brief/text": return route.fulfill({ contentType: "text/plain", body: "Saved trial draft" });
      default: return route.fulfill({ status: 404 });
    }
  });

  async function openTrial(tab) {
    await tab.getByRole("button", { name: "Get Started", exact: true }).click();
    await tab.getByRole("heading", { name: "Tell us about your project." }).waitFor();
    assert.equal(await tab.getByText("Reopen a project").count(), 0);
    assert.equal(await tab.getByLabel("Username").count(), 0);
  }

  try {
    await otherPage.setViewportSize({ width: 390, height: 844 });
    await otherPage.emulateMedia({ reducedMotion: "reduce" });
    await Promise.all([page.goto(base), otherPage.goto(base)]);
    assert.equal(await otherPage.evaluate(() => document.documentElement.scrollWidth === innerWidth), true);
    assert.equal(await otherPage.locator(".bl-hero .bl-line").first().evaluate(item => getComputedStyle(item).animationName), "none");
    await page.getByRole("link", { name: "See the walkthrough" }).click();
    const recording = page.getByLabel("Briefly product demo");
    assert.equal(await recording.evaluate(video => video.controls && video.paused && video.preload === "none"), true);
    await recording.evaluate(async video => { video.muted = true; await video.play(); });
    await page.waitForFunction(() => document.querySelector("video").currentTime > .25);
    assert.equal(await recording.evaluate(video => Math.round(video.duration)), 40);
    await recording.evaluate(video => video.pause());
    await page.getByRole("heading", { name: "What are you building?" }).waitFor();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await page.getByRole("radio", { name: "Order and pay online" }).check();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await page.getByText("Customers order and pay for custom cakes online.").waitFor();
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await page.getByText("Let customers pay online when they place a custom cake order.").waitFor();
    assert.equal(projects.size, 0);
    await page.getByRole("button", { name: "Start your own brief" }).click();
    await page.getByRole("heading", { name: "Tell us about your project." }).waitFor();
    assert.equal(new URL(page.url()).hash, "");
    await page.waitForFunction(() => scrollY === 0);
    await otherPage.locator(".bl-nav").getByRole("button", { name: "Use Briefly" }).click();
    for (const tab of [page, otherPage]) {
      await tab.getByRole("button", { name: "Use example" }).click();
      await tab.getByRole("button", { name: "Start brief" }).click();
      await tab.getByText("The public trial budget cannot cover this step.", { exact: true }).waitFor();
      assert.equal(await tab.evaluate(() => Object.keys(sessionStorage).some(key => key.startsWith("briefready.owner."))), false);
    }
    assert.equal(projects.size, 2);
    await page.getByRole("button", { name: "View saved draft" }).click();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download text" }).click();
    assert.equal((await download).suggestedFilename(), "BriefReady_Project_Brief.txt");
    assert.equal(await otherPage.getByRole("button", { name: "View saved draft" }).count(), 0);
    await page.reload();
    await openTrial(page);
    assert.equal(projects.size, 2);
    await page.getByRole("button", { name: "Leave trial", exact: true }).click();
    await page.getByRole("button", { name: "Get Started", exact: true }).waitFor();
    trialState = "budget_exhausted";
    await page.reload();
    await page.locator(".bl-footer").getByRole("button", { name: "Use Briefly" }).click();
    await page.getByText("The public trial has reached its testing budget.", { exact: true }).waitFor();
    await page.getByRole("button", { name: "Use example" }).click();
    assert.equal(await page.getByRole("button", { name: "Start brief", exact: true }).isDisabled(), true);
    assert.equal(await page.getByLabel("Username").count(), 0);
    assert.equal(projects.size, 2);
    trialState = "disabled";
    await page.reload();
    await openTrial(page);
    await page.getByText("Public project creation is currently disabled.", { exact: true }).waitFor();
    assert.equal(await page.getByLabel("Password").count(), 0);
  } finally {
    await context.close();
  }
}

async function main() {
  const server = createServer(async (request, response) => {
    const path = new URL(request.url, "http://localhost").pathname;
    const file = join(__dirname, "../dist", path === "/" ? "index.html" : path);
    try {
      response.setHeader("Content-Type", types[extname(file)] ?? "application/octet-stream");
      response.end(await readFile(file));
    } catch { response.writeHead(404).end(); }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    const browser = await chromium.launch({ channel: "msedge", headless: true });
    try {
      await visit(browser, base, false);
      await visit(browser, base, true);
      await visitPublicTrial(browser, base);
      console.log("Passed completed, incomplete, and accountless public trial browser journeys.");
    } finally { await browser.close(); }
  } finally { server.close(); }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
