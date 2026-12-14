// Run against a conversation-enabled Vite build. A disposable speech grant enables the live Azure probe.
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

const types = { ".html": "text/html", ".js": "application/javascript", ".css": "text/css" };
const questions = [
  { id: "booking", prompt: "How should workshop bookings be confirmed?" },
  { id: "budget", prompt: "What is the project budget?" },
];
const heard = "The project budget is ₹5,000.";
const correction = "85,000";
const explanation = "Booking requests need staff approval before they are confirmed.";
const speechGrant = process.env.BRIEFREADY_BROWSER_SPEECH_GRANT
  ? JSON.parse(process.env.BRIEFREADY_BROWSER_SPEECH_GRANT) : null;

async function visit(browser, base, incomplete) {
  const page = await browser.newPage();
  const browserErrors = [];
  page.on("pageerror", error => browserErrors.push(error.message));
  await page.addInitScript(({ heard }) => {
    sessionStorage.setItem("briefready.owner.invite-fixture", JSON.stringify({ project_id: "fixture", owner_token: "fixture" }));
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
  let coldStart = !speechGrant;
  let replays = 0;
  let sessionToken;
  let expireOnAnswer = !speechGrant && !incomplete;
  const password = randomUUID();
  await page.route("**/api/auth/login", async route => {
    const body = route.request().postDataJSON();
    if (body.username !== "fixture-judge" || body.password !== password) {
      return route.fulfill({ status: 401, json: { detail: {
        code: "invalid_credentials", message: "Invalid username or password.",
      } } });
    }
    sessionToken = randomUUID();
    return route.fulfill({ json: { access_token: sessionToken, expires_in: 28800,
      account: { id: "invite-fixture", username: "fixture-judge", role: "judge" } } });
  });
  async function signIn({ landing = false, invalid = false } = {}) {
    if (landing) {
      await page.getByRole("heading", { name: "Let's build something together." }).waitFor();
      await page.getByRole("button", { name: "Get Started", exact: true }).click();
    }
    await page.getByLabel("Username", { exact: true }).fill("fixture-judge");
    const passwordInput = page.getByLabel("Password", { exact: true });
    if (invalid) {
      await passwordInput.fill(randomUUID());
      await page.getByRole("button", { name: "Show password" }).click();
      assert.equal(await passwordInput.getAttribute("type"), "text");
      await page.getByRole("button", { name: "Hide password" }).click();
      assert.equal(await passwordInput.getAttribute("type"), "password");
      await page.getByRole("button", { name: "Sign in", exact: true }).click();
      await page.getByText("Invalid username or password.", { exact: true }).waitFor();
    }
    await passwordInput.fill(password);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
  }
  const answers = [];
  const keysByPath = new Map();
  await page.route("**/api/projects/fixture**", async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/projects/fixture", "");
    const send = (json, status = 200) => route.fulfill({ status, json });
    assert.equal(request.headers().authorization, `Bearer ${sessionToken}`);
    assert.equal(request.headers()["x-project-token"], "Bearer fixture");
    const version = step + 1;
    if (path === "") return send({ raw_request: "A website for workshop bookings.", version, secondary_stopped: false });
    if (path === "/requirements") {
      if (coldStart) {
        coldStart = false;
        return send({}, 503);
      }
      return send([]);
    }
    if (path === "/speech/token" && speechGrant) return send(speechGrant);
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
      if (expireOnAnswer && text === "Staff confirm bookings manually.") {
        expireOnAnswer = false;
        return send({ detail: { code: "session_required", message: "Sign in to continue." } }, 401);
      }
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
      if (!speechGrant && incomplete && step === 1 && !pending) {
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
      if (!speechGrant && step === 1) return route.abort("connectionreset");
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
  await signIn({ landing: true, invalid: !speechGrant && !incomplete });
  await page.getByRole("heading", { name: questions[0].prompt }).waitFor();
  if (speechGrant) {
    async function playback(prompt, priorPlays) {
      return page.waitForFunction(({ prompt, priorPlays }) => {
        if (window.managedPlays > priorPlays) return "Azure playback started";
        if (window.spoken.includes(prompt)) return "browser fallback requested";
        return false;
      }, { prompt, priorPlays }, { timeout: 25000 }).then(result => result.jsonValue(), () => "no playback observed");
    }
    const first = await playback(questions[0].prompt, 0);
    await page.getByRole("button", { name: "Type instead" }).click();
    await page.getByRole("textbox", { name: "Your answer" }).fill("Staff confirm bookings manually.");
    const priorPlays = await page.evaluate(() => window.managedPlays);
    await page.getByRole("button", { name: "Send answer" }).click();
    await page.getByRole("heading", { name: questions[1].prompt }).waitFor();
    const second = await playback(questions[1].prompt, priorPlays);
    console.log("First primary:", first, incomplete ? "| Secondary follow-up:" : "| Next primary:", second);
    await page.close();
    assert.equal(first, "Azure playback started");
    assert.equal(second, "Azure playback started");
    return;
  }
  await page.waitForFunction(prompt => window.spoken.includes(prompt), questions[0].prompt);
  await page.getByRole("button", { name: "Type instead" }).click();
  await page.getByRole("textbox", { name: "Your answer" }).fill("What does a booking request mean?");
  await page.getByRole("button", { name: "Send answer" }).click();
  await page.getByText("We got your question.", { exact: true }).waitFor();
  await page.getByText(explanation, { exact: true }).waitFor();
  assert.deepEqual(answers, []);
  await page.getByRole("textbox", { name: "Your answer" }).fill("Staff confirm bookings manually.");
  await page.getByRole("button", { name: "Send answer" }).click();
  if (!incomplete) {
    await page.getByRole("heading", { name: "Sign in again" }).waitFor();
    await signIn();
    assert.equal(await page.getByRole("textbox", { name: "Your answer" }).inputValue(), "Staff confirm bookings manually.");
    await page.getByRole("button", { name: "Send answer" }).click();
  }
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
  if (!speechGrant && incomplete) {
    await page.getByRole("button", { name: "Retry saved answer" }).waitFor();
    await page.reload();
    await signIn({ landing: true });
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
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await page.getByRole("button", { name: "Get Started", exact: true }).waitFor();
  assert.deepEqual(browserErrors, []);
  await page.close();
}

async function visitPublicDemo(browser, base) {
  const page = await browser.newPage();
  const demo = { username: "fixture-public-demo", password: randomUUID() };
  await page.route("**/api/auth/demo", async route => route.fulfill({ json: demo }));
  await page.route("**/api/auth/login", async route => {
    assert.deepEqual(route.request().postDataJSON(), demo);
    return route.fulfill({ json: { access_token: randomUUID(), expires_in: 28800,
      account: { id: randomUUID(), username: demo.username, role: "demo" } } });
  });
  await page.goto(base);
  await page.getByRole("button", { name: "Get Started", exact: true }).click();
  const panel = page.getByRole("region", { name: "Public demo account" });
  await panel.getByText(demo.username, { exact: true }).waitFor();
  await panel.getByText(demo.password, { exact: true }).waitFor();
  await panel.getByRole("button", { name: "Sign in as demo" }).click();
  await page.getByRole("heading", { name: "Tell us about your project." }).waitFor();
  await page.close();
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
      if (!speechGrant) {
        await visitPublicDemo(browser, base);
        console.log("Passed completed, incomplete, and public demo sign-in browser journeys.");
      }
    } finally { await browser.close(); }
  } finally { server.close(); }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
