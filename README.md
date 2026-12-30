# Briefly (BriefReady)

**Briefly** (*Your partner in turning ideas into work done right.*) turns a website, service, or e-commerce request into an evidence-backed project brief through adaptive clarification, virtual freelancer review, interactive doubts, and document verification.

## Individual Laptop Setup

Follow these steps to clone and run the full stack locally on **Windows (PowerShell)** or **macOS / Linux**.

### 1. Prerequisites

- **Python 3.11+** (tested locally on Python 3.14)
- **Node.js 24.x** and npm (`frontend/package.json` targets Node 24)
- **PostgreSQL 17** — either via **Docker Desktop** (`compose.yaml` included) or a local PostgreSQL installation
- **Azure OpenAI credentials** — endpoint, API key, and model deployment names (`light`, `primary`, and optionally `reasoning` / `conversation`)
- **PDF export native libraries (for `/brief/pdf`)**:
  - **macOS:** `brew install pango gdk-pixbuf libffi` (if WeasyPrint reports missing shared libraries)
  - **Linux (Ubuntu/Debian):** `sudo apt-get install libpango-1.0-0 libpangoft2-1.0-0 libgdk-pixbuf-2.0-0`
  - **Windows:** install GTK/Pango (or set `WEASYPRINT_DLL_DIRECTORIES` in `.env` if WeasyPrint cannot locate Pango/Fontconfig DLLs; an existing Tesseract install on `PATH` may also supply them)

### 2. Clone and create environment files

```powershell
git clone <your-repo-url>
cd Brief-Discuss
```

1. **Backend `.env`:** copy `.env.example` to `.env` in the repository root and fill in at minimum:

   | Variable | Notes |
   |---|---|
   | `DATABASE_URL` | Keep `postgresql+psycopg://briefready:briefready@localhost:5432/briefready` if using Docker Compose below |
   | `BRIEFREADY_JWT_SECRET` | Random secret of at least 32 characters (generate below) |
   | `API_PROVIDER` | `azure` |
   | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` | Your Azure OpenAI resource URL and key |
   | `AZURE_OPENAI_LIGHT_DEPLOYMENT`, `AZURE_OPENAI_PRIMARY_DEPLOYMENT` | Required deployment names (`AZURE_OPENAI_REASONING_DEPLOYMENT` defaults to light if blank) |
   | `BRIEFREADY_MANAGED_SPEECH_ENABLED` | Set `false` to use built-in browser speech recognition/TTS without Azure Speech, or set `true` with `AZURE_SPEECH_REGION` + `AZURE_SPEECH_KEY` |

   Optional local workflow toggles in `.env`:
   - `BRIEFREADY_CONVERSATION_ENABLED=true` + `AZURE_OPENAI_CONVERSATION_DEPLOYMENT=<deployment>` for interactive voice/doubt Q&A
   - `BRIEFREADY_LIVING_BRIEF_ENABLED=true` for post-brief change proposals and version history
   - `BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED=true` (requires installing the `[workflow-compiler]` extra below)
   - Leave `BRIEFREADY_WORKING_MEMORY_URL` blank unless running a local Redis instance

2. **Frontend `frontend/.env.local`:** copy `frontend/.env.example` to `frontend/.env.local`:

   ```dotenv
   VITE_API_BASE_URL=
   VITE_CONVERSATION_ENABLED=true
   VITE_MANAGED_SPEECH_ENABLED=false
   ```

   Keep `VITE_API_BASE_URL` blank locally so Vite forwards `/api/*` requests directly to `http://127.0.0.1:8000`. Match `VITE_CONVERSATION_ENABLED` and `VITE_MANAGED_SPEECH_ENABLED` with your backend `.env` settings.

### 3. Install dependencies

**Windows (PowerShell):**

```powershell
py -m venv venv
.\venv\Scripts\python.exe -m pip install -e ".\backend[dev,working-memory]"
# Optional: include symbolic compiler extras (spaCy + Z3) if enabling BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED=true
# .\venv\Scripts\python.exe -m pip install -e ".\backend[dev,working-memory,workflow-compiler]"

npm --prefix frontend ci
```

**macOS / Linux:**

```bash
python3 -m venv venv
./venv/bin/python -m pip install -e "./backend[dev,working-memory]"
# Optional symbolic extras: ./venv/bin/python -m pip install -e "./backend[dev,working-memory,workflow-compiler]"

npm --prefix frontend ci
```

### 4. Start PostgreSQL, migrate database, and seed your login accounts

Start PostgreSQL via Docker Compose (or verify your local Postgres server matches `DATABASE_URL`):

```powershell
docker compose up -d --wait postgres
```

Run Alembic migrations (`load_settings()` automatically reads your root `.env`):

```powershell
# Windows PowerShell
.\venv\Scripts\python.exe -m alembic -c backend/alembic.ini upgrade head

# macOS / Linux
./venv/bin/python -m alembic -c backend/alembic.ini upgrade head
```

Seed the invite-only `admin` and `judge` login accounts. Note that `briefready.accounts` reads credentials from **process environment variables** (use distinct lowercase ASCII usernames and passwords of **12–1024 characters**):

**Windows (PowerShell):**

```powershell
$env:DATABASE_URL = "postgresql+psycopg://briefready:briefready@localhost:5432/briefready"
$env:BRIEFREADY_JWT_SECRET = .\venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
$env:BRIEFREADY_ADMIN_USERNAME = Read-Host "Admin username"
$env:BRIEFREADY_ADMIN_PASSWORD = Read-Host -MaskInput "Admin password (12+ chars)"
$env:BRIEFREADY_JUDGE_USERNAME = Read-Host "Judge username"
$env:BRIEFREADY_JUDGE_PASSWORD = Read-Host -MaskInput "Judge password (12+ chars)"
.\venv\Scripts\python.exe -m briefready.accounts seed
```

**macOS / Linux:**

```bash
export DATABASE_URL="postgresql+psycopg://briefready:briefready@localhost:5432/briefready"
export BRIEFREADY_JWT_SECRET="$(./venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))')"
read -p "Admin username: " BRIEFREADY_ADMIN_USERNAME && export BRIEFREADY_ADMIN_USERNAME
read -s -p "Admin password (12+ chars): " BRIEFREADY_ADMIN_PASSWORD && echo && export BRIEFREADY_ADMIN_PASSWORD
read -p "Judge username: " BRIEFREADY_JUDGE_USERNAME && export BRIEFREADY_JUDGE_USERNAME
read -s -p "Judge password (12+ chars): " BRIEFREADY_JUDGE_PASSWORD && echo && export BRIEFREADY_JUDGE_PASSWORD
./venv/bin/python -m briefready.accounts seed
```

> Put the same `BRIEFREADY_JWT_SECRET` inside `.env` so restarts keep tokens valid (or omit setting `BRIEFREADY_JWT_SECRET` in `.env` only if you expect tokens to expire on restart). See [`INVITE_AUTH.md`](INVITE_AUTH.md) for password resets and legacy project assignment commands.

### 5. Run the app locally

**Terminal 1 — Backend API (`http://127.0.0.1:8000`):**

```powershell
# Windows PowerShell
.\venv\Scripts\python.exe -m uvicorn briefready.main:app --reload --host 127.0.0.1 --port 8000

# macOS / Linux
./venv/bin/python -m uvicorn briefready.main:app --reload --host 127.0.0.1 --port 8000
```

Verify the health endpoint at <http://127.0.0.1:8000/api/health> (expected JSON: `{"status":"ok"}`).

**Terminal 2 — Frontend Vite dev server (`http://localhost:5173`):**

```powershell
npm --prefix frontend run dev
```

Open <http://localhost:5173> in a modern desktop browser (Edge/Chrome recommended for Web Speech voice features), click **Sign in**, and log in with the `admin` or `judge` username/password you seeded in Step 4.

### Local Checks

- **Backend tests:** `.\venv\Scripts\python.exe -m pytest backend/tests` (or `./venv/bin/python -m pytest backend/tests`)
- **Frontend typecheck & build:** `npm --prefix frontend test && npm --prefix frontend run build`
- **Frontend unit tests:** `node --test frontend/tests/captured-details.test.cjs frontend/tests/speech-and-ui.test.cjs`
- **Browser E2E (Windows w/ Edge installed):** `node frontend/tests/edge-e2e.cjs` (after running `VITE_CONVERSATION_ENABLED=true npm --prefix frontend run build`)

## Deploy to Vercel and Render

The landing page is public. Before opening the workspace, configure the backend invite credentials and signing secret using the [invite authentication deployment guide](INVITE_AUTH.md). Direct brief links also require a signed-in invitee.

1. Inspect `git status --short --untracked-files=all`, then stage and commit the repo. Keep `.env` files, local exports, caches, and dependency folders out of Git. The sample env files, migrations, test fixtures, and lockfile belong in the repo. Push your commit to GitHub.
2. Create the Vercel project with **Root Directory** set to `frontend`. Note its production URL. The included Vercel config builds Vite with npm and serves direct links to shared briefs. Use Node.js 24. [Vercel Vite setup](https://vercel.com/docs/frameworks/frontend/vite)
3. On Render, create a Blueprint from the GitHub repo using the root `render.yaml`. Use a PostgreSQL database that Render can reach. For Supabase, use the **Session pooler** on port `5432` or a reachable direct connection. The runtime uses prepared statements and needs permission to apply Alembic migrations and create LangGraph checkpoint tables. The container applies the migrations before opening Render's `PORT`. [Render Blueprint reference](https://render.com/docs/blueprint-spec) · [Supabase connection types](https://supabase.com/docs/guides/database/connecting-to-postgres)
4. Set the environment variables below. Redeploy Render after changing its allowlist and rebuild Vercel after changing the API URL.

| Where | Variable | Value |
|---|---|---|
| Render | `DATABASE_URL` | Your PostgreSQL connection URI, with SSL enabled for a hosted database |
| Render | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` | Your Azure resource endpoint and key |
| Render | `AZURE_OPENAI_LIGHT_DEPLOYMENT`, `AZURE_OPENAI_PRIMARY_DEPLOYMENT`, `AZURE_OPENAI_REASONING_DEPLOYMENT` | Your deployed Azure model names |
| Render | `CORS_ALLOWED_ORIGINS` | Exact Vercel origin, such as `https://briefready.vercel.app`. Separate explicitly approved preview or custom origins with commas. |
| Vercel | `VITE_API_BASE_URL` | Render origin, such as `https://briefready-api.onrender.com`. The app appends `/api` routes. |

Render supplies `API_PROVIDER=azure` and `PRIMARY_ENGINE=adaptive` from the Blueprint. For Slack share links, set `PUBLIC_APP_URL` to the Vercel origin on Render. Optional Slack and Foundry settings are in `.env.example`. The Vercel API URL is public. Keep all keys and database credentials on Render.

After deployment, open `/api/health` on Render, then open the Vercel page and test project creation, an answer, PDF download, and a direct share link. Local development still uses the Vite `/api` proxy when `VITE_API_BASE_URL` is blank.

### Open the public trial

Apply Alembic migration `0016_public_trial` using the normal backend deploy command. Set the following on the backend and use the same values on every API worker. The old shared demo credentials and sessions are retired.

| Variable | Value |
| --- | --- |
| `BRIEFREADY_PUBLIC_TRIAL_ENABLED` | `true` after choosing the budget and rates |
| `BRIEFREADY_PUBLIC_TRIAL_BUDGET_USD` | Total lifetime USD allowance across all guest projects |
| `BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION` | Highest uncached input USD rate per million tokens across every reachable Azure deployment |
| `BRIEFREADY_PUBLIC_TRIAL_OUTPUT_USD_PER_MILLION` | Highest output USD rate per million tokens across those deployments, including fallbacks |
| `BRIEFREADY_PUBLIC_TRIAL_SCREENING_USD_PER_CALL` | Upper bound in USD for a single worst-case Microsoft Decisions screening request. The trial charges this amount for each request, including blocked input and timeouts. |
| `BRIEFREADY_PUBLIC_TRIAL_MAX_OUTPUT_TOKENS` | Per-attempt Azure output ceiling including reasoning tokens. Defaults to `8192`. |
| `BRIEFREADY_PUBLIC_TRIAL_RETENTION_HOURS` | Project lifetime from creation. Defaults to `24`. |
| `BRIEFREADY_PUBLIC_TRIAL_ACTIVE_PROJECTS` | Concurrent unexpired guest project limit. Defaults to `100`. |

Use the rates for your Azure resources, regions and deployment types. Include every deployment used by optional workflow stages and retries. The app reserves Azure OpenAI spend against the ceiling rates and reconciles valid usage. Set `MICROSOFT_DECISIONS_ENDPOINT`, `MICROSOFT_DECISIONS_DEPLOYMENT`, and `MICROSOFT_DECISIONS_API_KEY` for the existing Foundry deployment. Set the screening cost ceiling to cover the largest accepted submission and all choice questions in one request. Public and invited submissions use the same screening rules while the trial is enabled. Set `BRIEFREADY_INPUT_SCREENING_ENABLED=true` to use the same gate on a private-only deployment. Azure billing, taxes, and workloads outside the trial are separate. [Azure Chat Completions parameters](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/chat) · [Microsoft Decisions choice API](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision)

Redeploy both services and open **Get Started** in two separate tabs. Each tab starts fresh and holds its project credential in memory. Visitors can copy or download a saved brief after the budget stops more model calls. Public trial users use browser speech or typing. An invited account can still sign in through **Invited sign-in**.

Expired guest projects become inaccessible immediately. The backend sweeps project records and matching LangGraph checkpoints every minute while it is running. Render Free may pause the sweep while the service sleeps. To purge expired projects independently of the web process, run `python -m briefready.trial_cleanup` against the deployment database from an operator job or terminal. The aggregate spend survives cleanup, restarts and redeploys. Raise `BRIEFREADY_PUBLIC_TRIAL_BUDGET_USD` to extend the same trial allowance, or set `BRIEFREADY_PUBLIC_TRIAL_ENABLED=false` to turn off public access. [Render Free service behavior](https://render.com/docs/free)

## Build window and provenance

The builder stated that this hackathon build window is **December 5 through December 7, 2026, 11:59 p.m. Asia/Calcutta** and directed implementation to begin on December 5. This is a builder-confirmed record, not an independently verified organizer rule. Preserve commit dates and disclose AI assistance, templates, external services, and reused code in the final submission.

## Historical implementation notes & feature references

Round 3 scope events, clarification doubts, and voice records require Alembic migrations through `0009_conversation_turns`. The optional working-memory cache uses `BRIEFREADY_WORKING_MEMORY_URL` on the backend. For local Python installs, install `./backend[working-memory]` to enable Redis connections. The Docker image includes that extra. Leave the URL blank to use PostgreSQL without a cache.

To exercise live scope tests, set `BRIEFREADY_TEST_POSTGRES_URL` to an isolated PostgreSQL database migrated to head and `BRIEFREADY_TEST_REDIS_URL` to an isolated Redis instance, then run `pytest backend/tests/test_round3_scope.py`. The fixtures create test projects, submit answers, edit requirements, and exercise the cache. Use dedicated test services.

The Round 3 symbolic compiler and scenario runner are opt-in for local evaluation. Install `./backend[workflow-compiler]`, then set `BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED=true` in an environment with the existing Azure configuration. The compiler uses the reasoning deployment for parsing and independent review. The owner simulation response includes `workflow_scenarios` with outcome traces, coverage limits, reuse counts, and prerequisite traces for eligible workflows. Eligible secondary questions can reference a saved trace through `scenario_trace_id`.

When appointment booking and delivery are active, `workflow_scenarios.shared_resource` reports a same-slot staff-pool probe. It uses reviewed combined capacity and sharing rules and records evidence and traces when both request orders can be analyzed. The synthetic requests consume one assignment each. Conditional or unsupported pool policies leave the result uncertain.

For the browser conversation panel, set `BRIEFREADY_CONVERSATION_ENABLED=true` and `AZURE_OPENAI_CONVERSATION_DEPLOYMENT` to the configured GPT-4.1 nano deployment on the backend. Set `VITE_CONVERSATION_ENABLED=true` when building or running the frontend. Owners can open **Ask about this project** during workflow processing. Submitted turns preserve the original and reviewed text, and possible requirements remain provisional until reviewed. **Use quote in answer** drafts a concrete quote for the current eligible text question. **Save answer** runs the regular submission and evidence checks. Formal spoken answers use the same evidence path as typed answers. The browser may send audio to its configured speech service.

When a Freelancer question linked to a workflow doubt is ready, choose **Open freelancer question here** to answer it inside the conversation. Use **Read freelancer question aloud** if speech playback is available. The saved answer counts toward the project's existing clarification budget.

To add volunteered requirements, open **Possible requirements to review**, select the client quotes to save, and choose an existing requirement for each correction. **Confirm selected requirements** saves the selection with evidence from the reviewed transcript. Uncertain suggestions stay provisional.

On the next Freelancer review, confirmed conversation quotes that have no local capability match enter a bounded discovery check. The owner simulation response includes each checked quote's evidence IDs and discovery status. A quote stays in confirmed requirements when discovery finds no supported catalogue match.

Conversation advice defaults off. For staging evaluation, set `BRIEFREADY_CONVERSATION_FOUNDRY_ENABLED=true` and configure `MICROSOFT_DECISIONS_ENDPOINT`, `MICROSOFT_DECISIONS_DEPLOYMENT`, and `MICROSOFT_DECISIONS_API_KEY` on the backend. It batches candidate quotes with related confirmed evidence and can ask the owner to clarify a quote before saving it. A timeout, unavailable provider, or invalid response falls back to normal conversation review. The separate capability classifier setting can remain off. [Microsoft Foundry Decision API](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision)

Azure Speech is the default for project recognition and playback. Set `AZURE_SPEECH_REGION` and `AZURE_SPEECH_KEY` on the backend. Browser speech can take over if Azure fails before it begins recognizing or playing, and typed input remains available. Initial intake uses browser dictation until the project has owner access. The resource key stays on the backend, and the browser keeps the short-lived token in memory. Set `BRIEFREADY_MANAGED_SPEECH_ENABLED=false` on the backend and build with `VITE_MANAGED_SPEECH_ENABLED=false` to use browser speech throughout. [Azure Speech authentication](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/rest-text-to-speech)

### Living Brief proposal API

Apply Alembic through `0011_living_brief_apply` and set `BRIEFREADY_LIVING_BRIEF_ENABLED=true` to test proposals. Authenticate with the project owner bearer token. The API documentation groups these routes under **living brief**.

1. Send `POST /api/projects/{project_id}/change-proposals` with an `Idempotency-Key` header and a body containing `expected_project_version`, `raw_request`, and optional `changes`.
2. Send `POST /api/projects/{project_id}/change-proposals/{proposal_id}/preview` with `expected_project_version` and `expected_proposal_version`. The preview shows previous and proposed values, evidence, affected workflows, and potential follow-up findings. Symbolic review uses the existing symbolic workflow flag and sends mapped proposed quotes to the configured compiler provider when available.
3. Use `PATCH` on the proposal to supply typed changes or rebase it after a project edit. Existing targets require their requirement ID and current requirement version. Use the proposal's `/discard` endpoint to close it.
4. Send `POST /api/projects/{project_id}/change-proposals/{proposal_id}/apply` with `confirm_apply: true`, both expected versions, and the latest `preview_token`. The receipt lists the applied revision, changed requirement IDs, and new follow-up question IDs. Repeating the same apply request returns the saved receipt. If the preview has no token, run the preview again.
5. Answer or defer any **Change follow-up** questions in the workspace. A change can issue up to three questions. The current final PDF requires a newly reviewed and finalized brief after the scope change.

For example, adding nationwide delivery to project revision 4 uses this create body.

```json
{
  "expected_project_version": 4,
  "raw_request": "Please add delivery across India.",
  "changes": [
    {"kind": "introduce_capability", "text": "Offer nationwide delivery across India."}
  ]
}
```

Open **Brief version history** in the owner workspace to read or download a saved version. The corresponding owner API routes are `GET /api/projects/{project_id}/brief/versions`, `/versions/{version}`, and `/versions/{version}/text` or `/pdf` under the same brief path. Use `before` and `limit` to page through the list. Versioned exports accept `mode=final` for a finalized snapshot with a verified audit. The existing `/brief/pdf?mode=final` route checks today's scope and approval. Earlier share links continue to display their original brief and its bound review status.

With Living Brief enabled and a saved brief available, open **Change the project brief** in the owner workspace. Save your request, use **Find likely targets** or add a proposed change directly, and select a requirement when the change replaces or removes one. **Preview impact** shows prior and proposed wording, affected workflows, and possible follow-up questions. Confirm the current preview to apply it. If another session edits a target, refresh the project and review that target's current version before rebasing. Applied changes continue through the ordinary follow-up, brief approval, and version history screens.

Enable `BRIEFREADY_NOVEL_WORKFLOW_ENABLED=true` alongside the symbolic flag to see provisional ideas under `novel_workflow_review` in the owner simulation response. Secondary questions continue to use evidence-backed findings. A traced question can include its durable `workflow_doubt_id` in planning metadata. `BRIEFREADY_WORKFLOW_RISK_WEIGHTS` accepts a JSON object containing weights for business impact, likelihood, dependencies, uncertainty, and inverse answer effort. The configured weights must sum to one.

`benchmarks/requests.json` contains twenty fictional requests with hand-labeled phrases and missing decisions. Comparative model evaluation is pending. See `IMPLEMENTATION_PLAN.md` for the block sequence and `decisions.md` for recorded choices.

Open **Freelancer review** in the owner workspace after analysis runs. The panel shows saved findings, exact client evidence, and the status of follow-up questions. With `BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED=true`, select a workflow and scenario to inspect recorded transitions, outcomes, and coverage. When scope changes, the panel labels older runs and older requirement evidence separately.

## Configuration and privacy

Copy `.env.example` to `.env` in the repository root and set your local values. FastAPI and Alembic load it automatically. Existing process variables take precedence, so deployments can set secrets through the host. `.env` is ignored by Git. Model keys and Slack webhook credentials stay server-side. Keep client requests out of benchmark fixtures and logs.

For managed PostgreSQL, paste the provider's direct connection URL into `DATABASE_URL`. The backend accepts both `postgres://` and `postgresql://` provider prefixes and uses Psycopg. Preserve the provider's TLS settings.

The backend includes owner-token-protected project routes. `POST /api/projects` accepts `{"raw_request":"..."}` and returns the owner token once. Send it as `Authorization: Bearer <token>` for later project operations. Store it privately; the MVP has no recovery flow.

The intended backend sequence is project creation → `/extract` (sends the original request to the external provider selected by `API_PROVIDER`) → `/requirements` review → `/questions/plan` and answers or deferrals → `/brief` generation and editing. Configure the Azure OpenAI deployments below. Clear client answers become cited requirements; uncertain answers stay unresolved. `GET /api/projects/{project_id}/workflow` recommends the next action from authoritative records. Every write uses a project or requirement version check where applicable. Manually edited briefs remain incomplete and unreviewed; an owner can review a current generated brief via `/brief/review`, run `/quality`, and explicitly finalize a labeled draft via `/brief/finalize`. An incomplete draft or unfinished semantic review requires separate acknowledgment. The owner-only `/brief/pdf` endpoint exports the latest snapshot. `POST /api/projects/{project_id}/delivery/slack` requires `confirm_send: true`, an idempotency key, the current project version, and the owner token. It sends a limited draft summary only when called and `SLACK_WEBHOOK_URL` is configured; an optional reviewed-brief link also requires `PUBLIC_APP_URL` and an active share ID/token. No webhook has been called during the build. These routes have not yet passed PostgreSQL, PDF, webhook, or provider integration tests. The frontend calls these routes through the Vite API proxy in development.

For read-only sharing, the owner calls `POST /api/projects/{project_id}/shares` with a reviewed brief ID and current project version. The response gives a share token once and a frontend path such as `/share/{share_id}#{share_token}`. The public backend read route is `GET /api/shares/{share_id}` with `X-Share-Token: <share_token>`; it returns only that fixed reviewed brief snapshot. Tokens do not expire automatically. The owner can list share metadata and revoke a link through the project shares routes. The read-only share page reads the token from the URL fragment and sends it in a request header. Live share verification is pending. The full original request is available only to the owner through the project route, not in newly generated shareable briefs.

Question API responses include a validated `form` with a supported input kind, curated options where applicable, help text, and a predefined visual key. The frontend renders the supported controls with contextual help and predefined illustrations.

The brief builder follows the custom prototype in a single scrolling page. Start Brief saves the request and prepares questions after the inline AI disclosure. Earlier answers, the draft, and delivery controls stay on that page. Slack uses the server's configured incoming webhook, and PDF preview uses the authenticated PDF endpoint.

The owner can download the latest snapshot as plain text at `/api/projects/{project_id}/brief/text`. Freelancer review reports `model_used=false` when it falls back to deterministic domain findings.

### Azure OpenAI

BriefReady uses Azure OpenAI for every generative stage. Set these values in the repository’s `.env` and restart the backend.

```dotenv
API_PROVIDER=azure
AZURE_OPENAI_ENDPOINT=https://your-resource.openai.azure.com
AZURE_OPENAI_API_KEY=
AZURE_OPENAI_LIGHT_DEPLOYMENT=
AZURE_OPENAI_PRIMARY_DEPLOYMENT=
AZURE_OPENAI_REASONING_DEPLOYMENT=
```

Use the deployment names from your Azure resource. Leave the reasoning deployment empty to reuse the light deployment. The v1 endpoint handles the API version. [Azure OpenAI v1 Chat Completions](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/chat)

## Freelancer dependency graph

Freelancer simulation uses NetworkX 3.6.1 and the validated `backend/src/briefready/domain/freelancer.v3.json` catalog. Current client evidence activates capabilities using curated aliases and, when available, independently reviewed model mappings. The graph runs first and gates provisional decisions on applicable capabilities and prerequisite answers. For example, a payment failure question requires a recognized online-payment answer; cash on delivery opens its own confirmation branch.

The model receives relevant evidence, prior answers and graph findings. It proposes scoped implementation tasks across twelve review dimensions. Novel gaps require task and evidence references plus a separate review for relevance, ownership, exclusions, resolved decisions and semantic duplicates. Provider failure preserves the deterministic results. Critical findings lead eligible questions, with at most three questions per group, two rounds and six total. Currently applicable findings left after stopping or exhausting the budget appear as unresolved items in the brief. Graph and engine versions are stored in simulation snapshots.

See [the freelancer evaluation](benchmarks/freelancer-v3-evaluation.md) for the synthetic corpus, commands, graph-only measurements and live model pilot results.

Install updated backend dependencies and apply migrations before starting the updated API:

```powershell
.\venv\Scripts\python.exe -m pip install -e ".\backend[dev]"
.\venv\Scripts\python.exe -m alembic -c backend/alembic.ini upgrade head
```

Migration 0003 preserves distinct graph-input snapshots at the same project version. Graph content or decision changes invalidate older results. Local verification: 52 backend tests passed, frontend production build passed, and offline PostgreSQL migration SQL generated successfully. Repository integration tests use SQLite in memory; live PostgreSQL migrations/restart, provider evaluation and browser acceptance remain pending.

## Adaptive primary clarification (DEC-077/078)

The active catalog is `backend/src/briefready/domain/decisions.v3.json`: 46 decision entries across seven overlapping groups covering purpose/audience, scope/content, customer journeys, commerce operations, visual/access needs, delivery/ownership, and acceptance. Each entry has applicability, prerequisite decisions, resolution guidance, form controls, impact/burden metadata and optional wording variants. Existing catalog IDs are preserved; general copy and product photo responsibility are distinct decisions. The old catalog priority values no longer control selection.

`question_scoring.py` first enforces scope, ownership, exclusions, resolved/deferred decisions and prerequisites. Eligible candidates receive heuristic scores for relevance (0.30), uncertainty (0.16), impact (0.25), dependency value (0.12), and topic coverage gain (0.17), minus answer burden (0.08) and overlap with the selected group (0.12). Relevant critical blockers are selected before group diversity. Weights, score threshold, group size and the default twelve-question budget are configurable in the catalog's `policy`. These are provisional weights, not calibrated confidence or quality measures.

Extraction proposes catalog links in the existing structured response. The separate support-review pass must approve which decisions are fully resolved. `decision_coverage.py` checks current requirement versions and exact project-owned evidence before suppressing questions. Narrow affirmative evidence patterns and existing answer records support old projects; partial product-photo evidence never resolves all product-content responsibilities. Owner revisions clear old mappings. Missing-item nominations cannot override a later supported answer. Resolved gap records remain stored as history and are shown separately in scope review; only current unresolved gaps contribute to the brief and quality report.

Inspect selection with owner authentication at `GET /api/projects/{project_id}/questions/planning`. It returns the catalog/group definitions, policy, selected questions, candidate score components, eligibility reasons, cited coverage and stop reason. Saved question responses include `planning` metadata. Planning is read-only; `/questions/plan` persists a group. Existing interrupt/resume and answer idempotency behavior remains. If the optional wording provider fails, curated wording is used. Replanning follows each resolved/deferred group. The question budget bounds interaction; remaining relevant decisions stay marked “To be confirmed” in an incomplete draft. Graph simulation shares the same evidence-backed coverage.

Apply migrations through **0004** before using this version:

```powershell
.\venv\Scripts\python.exe -m alembic -c backend/alembic.ini upgrade head
```

Verification for this refinement: **95 backend tests passed**, including bounded deterministic selection on twenty fictional request fixtures and API/repository integration with SQLite and the memory checkpointer. Frontend production build and PostgreSQL offline upgrade SQL generation passed. Live PostgreSQL migration/restart, provider effectiveness evaluation and browser acceptance remain pending; the fixture checks do not establish real-user question quality.

## Client-facing document format (DEC-079/080)

Catalog v4 (`decisions.v4.json`) adds six basic-info questions: project title, business/organization, client representative, role, contact to print, and recipient/freelancer. These use their own six-question allowance before the existing twelve-question scope budget and can be deferred. They use the existing owner-protected answers and evidence, without a new model call or migration. Contact inclusion is optional; basic-info questions use curated wording, and profile answers are excluded from optional question-wording context.

The brief, copied text, text download and PDF now share a clean project-specification structure: Project Overview, Project Goals, Audience and User Experience, Project Scope, Core Functionality, Visual and Content Direction, Delivery and Handover, Project Contacts, and Items to Confirm where needed. The PDF uses A4 pages, serif text, navy headings, thin rules and aligned client metadata. Sections have no numbers; the document omits internal status labels, counters, raw decision keys and evidence quotations. Evidence and review controls remain in the owner workspace. Unknown details remain “To be confirmed”; sample reference claims and unconfirmed AI summaries never become scope.

Restart the backend and refresh the frontend after updating. For an existing project, choose **Complete client details**, answer or defer the questions, then **Regenerate from scope**. Previously saved snapshots keep their original contents. The prepared date is anchored to the first brief snapshot. Apply existing migrations through 0004 if not already applied; this formatting update adds no migration.

The existing WeasyPrint dependency is required for PDF export. Linux deployments need compatible native Pango/Fontconfig libraries. On Windows, configure `WEASYPRINT_DLL_DIRECTORIES` if needed; an installed compatible Tesseract runtime on PATH can also supply native libraries. Existing `FONTCONFIG_FILE` configuration is respected; otherwise the app supplies a temporary Windows font configuration for its process. No system settings are changed. Native library availability remains an environment requirement.

Latest verification: **102 backend tests passed** with 19 dependency/native-library deprecation warnings; the real PDF rendering test ran without skipping. Frontend production build passed. The fictional sample at `output/pdf/briefready-project-brief-sample.pdf` was generated through WeasyPrint, rasterized and visually checked on both pages. Some native Fontconfig/GLib diagnostics remain on this Windows machine; fonts were embedded and the inspected output was legible. Live browser, PostgreSQL and provider acceptance remain pending.

## Slot-guided primary engine (DEC-108)

Set `PRIMARY_ENGINE=adaptive` to use adaptive primary questions on new projects. `fixed` uses the same Azure interpretation and eligibility rules with fixed ordering. `baseline` remains the default when the setting is absent. Existing projects retain their question strategy. The default budgets are five primary and three secondary questions.

The adaptive path stores raw input, runs local structured interpretation or one Azure delta pass, then chooses the next question locally. On completion, the pipeline reloads stored input for batched extraction and support review, records message coverage, and continues to the existing freelancer and brief stages. An exhausted compilation failure yields an unvalidated incomplete draft. Existing project records without adaptive state stay on the baseline workflow.

The post-window MVP follow-up requires Alembic head `0006_workflow_stages`. Apply `alembic upgrade head` before starting this version. Automatic advancement uses revision-bound leases and stores stage outcomes. The canonical publication policy requires a new audit before a brief generated under an older validation contract can be exported as validated. Development status, benchmark samples, and verification gaps are tracked in the implementation plan.

Use a GPT-6 Luna deployment for `AZURE_OPENAI_PRIMARY_DEPLOYMENT` in adaptive and fixed mode. The Azure reasoning deployment handles both primary compilation passes. The existing light and reasoning deployments serve downstream inference. Optional Microsoft Decisions classification calls its separate Azure Foundry resource.

Run `python benchmarks/evaluate_primary.py annotations.json observations.json` once independent annotations and recorded runs are available. Supply one observation per case for each of `baseline`, `fixed` and `adaptive`. Annotations can provide `turns` keyed by stable response IDs with `intents` and canonical `slot_facts`, plus `essential_slots`, `slot_states`, and `material_facts`. Observations can provide the corresponding turn predictions with `processing_ms` and `model_calls`, observed `slot_states`, `covered_slots_before_simulation`, `intake_facts`, `facts_before_compilation`, `compiled_facts`, `final_facts`, and question counts, tokens, and processing times. Use independently labeled redundancy counts. Use the same model and catalog in fixed and adaptive runs. The scorer reports missing measurements as JSON `null` where the metric is unavailable.

