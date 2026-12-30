# Briefly (BriefReady)

[![CI](https://github.com/avg03/Brief-Discuss/actions/workflows/ci.yml/badge.svg)](https://github.com/avg03/Brief-Discuss/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-8c294b)](LICENSE)
[![React and TypeScript](https://img.shields.io/badge/React-TypeScript-3178c6)](#architecture)
[![FastAPI and LangGraph](https://img.shields.io/badge/FastAPI-LangGraph-087f73)](#architecture)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-336791)](#architecture)

**From first idea to a clear brief.** Briefly turns a conversation about a website or online store into an editable project brief. A client types or dictates an idea, answers questions about the work, and reviews a brief before handing it to a freelancer.

## Product overview and impact

- **For clients and business owners.** Describe what the site needs to do in your own words and see the decisions that still need your input.
- **For freelancers.** Start discovery with a shared record of agreed scope, supporting evidence, and open questions that could affect an estimate or delivery plan.
- **For both.** The workspace distinguishes **Confirmed**, **Unclear**, and **Missing**. A virtual freelancer looks for gaps such as booking rules or payment failures. The brief keeps unresolved items visible and can be copied or exported as text or PDF.

## Watch the demo

[![Watch the 40-second Briefly demo](frontend/src/assets/briefly-demo-poster.webp)](frontend/src/assets/briefly-demo.mp4)

[Open the 40-second MP4](frontend/src/assets/briefly-demo.mp4). The recording follows a ceramics studio from intake through clarification, freelancer recommendations, evidence review, and brief versions. The landing page also has an interactive bakery walkthrough.

## Architecture

![Briefly architecture. The React workspace sends text or voice to the FastAPI and LangGraph backend, which uses PostgreSQL, Azure OpenAI, and Microsoft Decisions to produce a reviewed brief for copy, text, or PDF export.](docs/briefly-architecture.png)

Briefly is a modular monolith. **React, TypeScript, and Vite** render the landing page, public workspace, schema-driven question controls, and brief review. Browser speech supports dictation and playback where available. Users can edit the transcript or type instead. **FastAPI and Pydantic** handle request validation, owner access, input screening, and the public spend gate.

### Overall system

```mermaid
flowchart LR
    visitor["Client or freelancer"] --> web["Vercel · React workspace"]
    web <-->|"HTTPS JSON and exports"| api["Render · FastAPI modular monolith"]
    api --> orchestration["LangGraph · stage routing and question interrupts"]
    api <-->|"Records, versions, public spend counter"| db[("PostgreSQL")]
    orchestration <-->|"Question checkpoint tables"| db
    orchestration --> catalog["Versioned domain JSON · NetworkX"]
    api <-->|"Input screening"| foundry["Microsoft Decisions · Foundry"]
    api <-->|"Structured inference"| azure["Azure OpenAI"]
    api -.->|"Optional working-memory projection"| cache[("Redis")]
    api -->|"Render text and PDF exports"| export["Brief delivery · Jinja2 and WeasyPrint"]
    api -.->|"Explicitly approved private delivery"| slack["Slack webhook"]
```

| Component | Responsibility |
| --- | --- |
| **LangGraph** | Coordinates intake, adaptive clarification, virtual freelancer review, and brief validation. Checkpoints preserve progress around question interruptions. |
| **PostgreSQL, SQLAlchemy, and Alembic** | Store authoritative project records, evidence, answers, and brief versions. LangGraph uses separate checkpoint tables in the same database. |
| **Azure OpenAI** | Interprets client input and proposes typed extraction, synthesis, and verification outputs. The backend validates those outputs before updating records. |
| **Microsoft Decisions on Foundry** | Screens submitted text and voice transcripts when the public trial is enabled. A confident `no` continues. A `yes` blocks submission. `review` and low-confidence results ask the user to rephrase. |
| **Versioned JSON and NetworkX** | Apply domain rules, prerequisites, and evidence coverage to select relevant questions and identify dependencies. Optional symbolic workflow checks use Z3. |
| **Jinja2 and WeasyPrint** | Render project briefs for PDF export. Protected sharing and explicitly approved Slack delivery are available when configured. |
| **Redis (optional)** | Caches reconstructible working-memory projections. PostgreSQL remains authoritative. |

### How a brief is built

1. The workspace accepts a project description and preserves the accepted source text. Model proposals must refer to client evidence before a requirement can be marked confirmed.
2. The question engine uses domain rules, prior answers, and dependency checks to pick what to ask next. Clients can defer decisions and continue with an incomplete draft.
3. Virtual freelancer review explores implementation scenarios against confirmed scope. Its findings are provisional and can lead to a second set of client questions.
4. The app assembles the brief, evaluates nine requirement-quality characteristics, and supports independent verification of the saved artifact. The client can review the text, export a labeled draft, or finalize an eligible brief.
5. With Living Brief enabled, a later request can be previewed against the current project revision before it is applied. Version history preserves previous brief snapshots.

### LangGraph execution graphs

**Automatic stage dispatch.** The advance endpoint checks the project revision and invokes this graph. Each automatic node returns to `inspect_project`, which rereads committed status before choosing the next action. User actions such as primary intake, answering, or brief review use their own API routes. [Dispatch implementation](backend/src/briefready/workflow_advance.py)

```mermaid
flowchart TD
    start([START]) --> inspect_project["inspect_project"]
    inspect_project -->|"compile_primary"| compile_primary["Compile primary answers"]
    inspect_project -->|"run_simulation"| run_simulation["Run freelancer simulation"]
    inspect_project -->|"plan_secondary"| plan_secondary["Plan secondary questions"]
    inspect_project -->|"generate_brief"| generate_brief["Generate brief"]
    inspect_project -->|"run_quality"| run_quality["Run quality audit"]
    compile_primary & run_simulation & plan_secondary & generate_brief & run_quality --> inspect_project
    inspect_project -->|"answer_secondary"| pause_for_questions["pause_for_questions"]
    pause_for_questions --> finish([END])
    inspect_project -->|"No automatic step"| finish
```

**Durable question pause and resume.** This graph handles both primary and secondary questions. It pauses at `wait_for_answer` and resumes the project's existing thread when an answer or deferral has been committed. The phase selects the resume marker. The project ID is the thread ID. [Question graph](backend/src/briefready/workflow.py) · [PostgreSQL checkpoint adapter](backend/src/briefready/checkpoint.py)

```mermaid
flowchart TD
    start([START]) --> mark_awaiting["mark_awaiting"]
    mark_awaiting --> wait_for_answer["wait_for_answer · interrupt and resume"]
    wait_for_answer -->|"primary"| primary_resumed["primary_resumed"]
    wait_for_answer -->|"secondary"| secondary_resumed["secondary_resumed"]
    primary_resumed & secondary_resumed --> finish([END])
```

### Access, cost, and data

- The public entry opens a fresh workspace without an account. `POST /api/projects` issues one project owner token. Subsequent project API requests use `X-Project-Token: Bearer <token>`. A public workspace keeps this token in memory. Copy or download a draft before closing the page.
- Private project APIs also require the account bearer token and owner assignment. Protected snapshot links require an invited account and their own scoped share token. Slack delivery requires explicit confirmation.
- Public Azure OpenAI attempts reserve against one PostgreSQL USD counter. Microsoft Decisions screening also charges that counter, including blocked submissions and ambiguous failures. Saved briefs remain exportable after the trial budget blocks more AI work.
- Public projects expire after 24 hours by default. A sweep removes expired project records and checkpoints. Use `python -m briefready.trial_cleanup` for an independent sweep when the host sleeps. Expiry preserves the aggregate spend counter.
- Submitted content may be sent to Azure OpenAI and Microsoft Foundry to perform the workflow. Provider keys, database credentials, and webhook secrets belong in the backend environment.

### Workflow and versioning details

- `GET /api/projects/{project_id}/workflow` reports the next action from the current project revision. Workflow advancement is revision-checked. Answer submissions include an `Idempotency-Key` so the app can retry an interrupted request without duplicating an answer.
- A Living Brief change proposal is previewed against a specific project revision and proposal version. Applying it requires explicit confirmation and the latest preview token. If the underlying scope changes, refresh and preview the change again before applying it.
- Brief version history links each saved document to its review state. A final export requires the applicable verification and finalization checks. An unresolved decision can remain visible in a labeled draft.

## Run locally

### Prerequisites

- Python **3.11+** (CI uses 3.14), Node.js **24**, npm, and PostgreSQL **17**. Docker Compose can start PostgreSQL for you.
- Azure OpenAI and Microsoft Decisions credentials for the live public workflow. The recorded and interactive landing demos can be viewed without them.
- WeasyPrint needs native font and text libraries for PDF export. On macOS or Linux, install Pango using your package manager. On Windows, use a compatible GTK/Pango installation or set `WEASYPRINT_DLL_DIRECTORIES` to the appropriate runtime path.

### Install and configure

```sh
git clone https://github.com/avg03/Brief-Discuss.git
cd Brief-Discuss
python -m venv venv
```

Activate the virtual environment with `./venv/Scripts/Activate.ps1` on PowerShell or `source venv/bin/activate` on macOS and Linux. Then run:

```sh
python -m pip install -e './backend[dev,working-memory]'
npm --prefix frontend ci
docker compose up -d --wait postgres
```

Copy [`.env.example`](.env.example) to `.env` at the repo root and [`frontend/.env.example`](frontend/.env.example) to `frontend/.env.local`. Keep `VITE_API_BASE_URL` blank for the local `/api` proxy. The default sample database URL matches Docker Compose. Set `API_PROVIDER=azure`, `PRIMARY_ENGINE=adaptive`, and your existing Azure resource settings. To submit through the public workspace locally, configure the [public trial settings](#open-the-public-trial) in the root `.env`.

```sh
python -m alembic -c backend/alembic.ini upgrade head
python -m uvicorn briefready.main:app --reload --host 127.0.0.1 --port 8000
```

In another terminal:

```sh
npm --prefix frontend run dev
```

Open [localhost:5173](http://localhost:5173) and choose **Use Briefly** to start a fresh workspace. Open [the local health endpoint](http://127.0.0.1:8000/api/health) to check that the API started. To test protected links, configure the JWT secret and invited accounts from `.env.example` and run `python -m briefready.accounts seed --if-configured` with those account settings in the process environment.

### Optional features

| Feature | Configuration |
| --- | --- |
| Conversation and voice questions | Set `BRIEFREADY_CONVERSATION_ENABLED=true`, `AZURE_OPENAI_CONVERSATION_DEPLOYMENT`, and `VITE_CONVERSATION_ENABLED=true`. Public visitors use browser speech. |
| Living Brief and version history | Set `BRIEFREADY_LIVING_BRIEF_ENABLED=true`. |
| Symbolic workflow compiler | Install the `workflow-compiler` backend extra and set `BRIEFREADY_SYMBOLIC_WORKFLOW_ENABLED=true`. |
| Redis working memory | Install the `working-memory` extra and set `BRIEFREADY_WORKING_MEMORY_URL`. |
| Protected sharing and Slack | Configure invite authentication for protected share links. Slack uses `SLACK_WEBHOOK_URL` and `PUBLIC_APP_URL` on the backend. |

### Local checks

```sh
python -m pytest backend/tests
npm --prefix frontend test
npm --prefix frontend run build
node --test frontend/tests/captured-details.test.cjs frontend/tests/speech-and-ui.test.cjs
```

For the PostgreSQL and Redis integration checks, provide isolated services via `BRIEFREADY_TEST_POSTGRES_URL` and `BRIEFREADY_TEST_REDIS_URL`. For the Edge journey, build with `VITE_CONVERSATION_ENABLED=true` and run `node frontend/tests/edge-e2e.cjs` on Windows with Edge installed.

## Deploy to Vercel and Render

1. Point Vercel at the `frontend` directory and use Node.js 24. Set `VITE_API_BASE_URL` to the Render backend origin.
2. Deploy the backend using [`render.yaml`](render.yaml). Set `DATABASE_URL`, `CORS_ALLOWED_ORIGINS` to the exact Vercel origin, and the Azure endpoint, API key, and deployment names. For Supabase, copy the **Session pooler** connection string on port `5432`, including the exact host and project-qualified user. [Supabase database connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres)
3. The [backend Dockerfile](backend/Dockerfile) applies Alembic migrations before opening Render's port. After startup, check `/api/health`. Configure the public trial below, then verify the Vercel workspace using a fictional project.

### Open the public trial

The backend requires migration `0016_public_trial` and the same spend settings on all API workers. Configure these variables on Render or in the local backend environment.

| Variable | Purpose |
| --- | --- |
| `BRIEFREADY_PUBLIC_TRIAL_ENABLED` | Set `true` once the budget and provider settings are configured. |
| `BRIEFREADY_PUBLIC_TRIAL_BUDGET_USD` | Lifetime USD cap shared by all public projects. |
| `BRIEFREADY_PUBLIC_TRIAL_INPUT_USD_PER_MILLION` | Highest uncached input USD rate per million tokens across reachable Azure deployments. |
| `BRIEFREADY_PUBLIC_TRIAL_OUTPUT_USD_PER_MILLION` | Highest output USD rate per million tokens across reachable deployments, including fallbacks. |
| `BRIEFREADY_PUBLIC_TRIAL_SCREENING_USD_PER_CALL` | Worst-case USD charge per Microsoft Decisions screening request. |
| `MICROSOFT_DECISIONS_ENDPOINT`, `MICROSOFT_DECISIONS_DEPLOYMENT`, `MICROSOFT_DECISIONS_API_KEY` | Your existing Foundry model deployment and credentials. |
| `BRIEFREADY_PUBLIC_TRIAL_MAX_OUTPUT_TOKENS` | Per-attempt Azure OpenAI output ceiling, including reasoning tokens. Defaults to `8192`. |
| `BRIEFREADY_PUBLIC_TRIAL_RETENTION_HOURS` | Public project lifetime. Defaults to `24`. |
| `BRIEFREADY_PUBLIC_TRIAL_ACTIVE_PROJECTS` | Maximum number of unexpired public projects. Defaults to `100`. |

Use your Azure deployment's regional and tier pricing when setting the ceilings. Redeploy after updating the backend environment, then check `/api/auth/public-trial` for `"state":"open"`. The landing page and recorded demo can be used while the trial is closed.

## Evaluation and provenance

- [Freelancer evaluation](benchmarks/freelancer-v3-evaluation.md) documents the fictional sample set, graph coverage measurements, and model pilot limits.
- [Production resilience audit](benchmarks/production-resilience-audit.md) records failure recovery and verification results.
- Built by `avg03`. The builder recorded December 5–7, 2026 as the hackathon window. Subsequent public-trial and interface work is post-window development. The product recording was supplied by the builder. The architecture illustration was generated with GPT Image. AI assistance and hosted Azure services were used during development.

## License

The project is licensed under the [MIT License](LICENSE). The bundled Press Start 2P font includes its own [SIL Open Font License notice](frontend/src/assets/press-start-2p-OFL.txt).
