# BriefReady

BriefReady turns a website or e-commerce request into an evidence-backed project brief through adaptive clarification, virtual freelancer review, and document verification.

## Deploy to Vercel and Render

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

## Build window and provenance

The builder stated that this hackathon build window is **December 5 through December 7, 2026, 11:59 p.m. Asia/Calcutta** and directed implementation to begin on December 5. This is a builder-confirmed record, not an independently verified organizer rule. Preserve commit dates and disclose AI assistance, templates, external services, and reused code in the final submission.

## Local setup

Requirements: Python 3.11 or newer and Node.js 24. The current local environment has Python 3.14.2 and Node.js 24.13.0. PostgreSQL and model credentials are needed for the unfinished project routes; the health check does not use them.

1. Create a Python virtual environment and install the API:

   ```powershell
   py -m venv venv
   .\venv\Scripts\python.exe -m pip install -e ".\backend[dev]"
   ```

2. For project routes, start local PostgreSQL, set `DATABASE_URL` from `.env.example`, and apply migrations from the repository root:

   ```powershell
   docker compose up -d --wait postgres
   $env:DATABASE_URL = "postgresql+psycopg://briefready:briefready@localhost:5432/briefready"
   .\venv\Scripts\python.exe -m alembic -c backend/alembic.ini upgrade head
   ```

3. Start the API in the same shell:

   ```powershell
   .\venv\Scripts\python.exe -m uvicorn briefready.main:app --reload
   ```

   Check <http://127.0.0.1:8000/api/health>; the expected response is `{"status":"ok"}`.

4. In another terminal, start the frontend workspace:

   ```powershell
   cd frontend
   npm ci
   npm run dev
   ```

   Open the URL printed by Vite, normally <http://localhost:5173>.

## Checks

From the repository root, run `.\venv\Scripts\python.exe -m pytest backend/tests`. From `frontend`, run `npm test` and `npm run build`.

`benchmarks/requests.json` contains twenty fictional requests with hand-labeled phrases and missing decisions. Comparative model evaluation is pending. See `IMPLEMENTATION_PLAN.md` for the block sequence and `decisions.md` for recorded choices.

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

