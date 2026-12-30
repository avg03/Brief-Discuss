# AGENTS.md — BriefReady

> Instructions for coding agents working in this repository. Read `IMPLEMENTATION_PLAN.md` and `decisions.md` before beginning any task. These instructions describe the **planned** architecture; do not assume components are already implemented.

## 1. Product mission and scope

BriefReady is a stateful AI requirements-elicitation and validation application for **freelance website and e-commerce projects**. A nontechnical client supplies a text or voice request, answers adaptive questions, and receives a reviewed, source-grounded brief that a freelancer can use. The system must distinguish **Confirmed**, **Unclear**, and **Missing** information, display supporting evidence where present, and never turn model assumptions into agreed facts.

This is a **solo-builder hackathon** project. Favor a reliable, demoable end-to-end implementation over unnecessary complexity. The official event build window is a hard gate: research and planning may be done beforehand as the rules permit, but judged implementation must take place inside the organizer's permitted window. Do not falsely represent earlier work as new work. Disclose significant AI use, templates, external services, and reused code.

## 2. Non-negotiable collaboration protocol

### 2.1 Report after **every completed implementation block**

An implementation block is a numbered block (`B0`–`B10`) in `IMPLEMENTATION_PLAN.md`, or a separately approved replacement block. **Immediately after completing each block, stop and send the builder a concise written completion report** before starting the next block. Include:

1. **Block / status:** ID, name, complete or partial.
2. **What was implemented:** observable behavior and key modules/files.
3. **Verification:** exact tests/commands run and results; clearly distinguish not run from passed.
4. **Architecture / decisions:** decision IDs added to `decisions.md`, and any deviation from plan.
5. **Demo / usage:** how the builder can verify the result.
6. **Known issues / next block:** blockers, limitations, and the next proposed block.

A block is not complete unless its acceptance criteria and relevant tests have been addressed. Do not claim that a stub, mocked UI, or unverified feature is production-ready. Never silently continue to the next block without reporting the completed block. If the next block is approved by the existing plan, continuing after the report is permitted unless the builder has asked to review first; **any architecture-changing decision requires separate explicit approval**.

### 2.2 Require approval **before major architectural changes**

**Do not implement any major change until the builder explicitly approves it.** Propose the change first, stating:
- Current design and proposed design.
- Why the change seems necessary and evidence supporting it.
- Alternatives and key trade-offs (complexity, cost, latency, security, scope).
- Which plan blocks, data contracts, and tests would change.
- A recommendation and the specific approval requested.

Examples that **always require approval**: changing the primary frontend/backend framework; replacing LangGraph; changing database or persistence topology; adding microservices, agents, RAG, a vector/graph database, or a new paid service; changing target domain/user; dropping required PS features; changing consent/access-sharing semantics; materially redesigning the core workflow or authoritative data model; introducing significant recurring cost or privacy exposure.

For small implementation decisions **within** the approved architecture, proceed autonomously, record the decision, and include its ID in the next block report. If scope is ambiguous, treat it as major and ask first. No response is **not** approval.

### 2.3 Record **every build decision** in `decisions.md`

`decisions.md` is the **living engineering decision log**. Record each meaningful decision made during the build, including routine implementation choices, before or contemporaneously with implementing it. For each entry include an ID, date, status, scope/block, decision, reason, alternatives/trade-offs, and consequences. For trivial decisions, brief entries are fine; related tiny decisions may be grouped if no rationale is lost. **Never silently overwrite past decisions**: append a superseding entry and cross-reference the prior ID.

Proposed major changes must be recorded as **Proposed / Awaiting approval**; mark **Approved** only after the user approves. User-approved changes must be reflected consistently in `AGENTS.md`, `IMPLEMENTATION_PLAN.md`, and code if applicable. Do not log credentials, private client content, or secret URLs. The log starts with the choices already agreed in this conversation; do not re-ask those choices absent a substantive reason.

## 3. Approved architecture (baseline)

| Layer | Technology | Responsibility |
|---|---|---|
| Frontend | React, TypeScript, Vite, Tailwind, shadcn/ui | Client input, schema-driven questions, guidance, review/edit/export |
| Backend | Python, FastAPI, Pydantic, SQLAlchemy, Alembic | APIs, validation, authorization, persistence and delivery |
| AI orchestration | LangGraph | Conditional routing, pause/resume for client answers, bounded loops |
| Models | Azure OpenAI for generation and optional Microsoft Decisions on Azure Foundry for capability classification | Extraction, implementation/scenario reasoning, brief synthesis, semantic validation |
| Knowledge | Versioned JSON + NetworkX DAG traversal (DEC-075) | Website/e-commerce requirements, decisions, dependencies, explanations |
| Persistence | PostgreSQL + LangGraph Postgres checkpointer | Authoritative business data separate from resumable execution state |
| Voice | Browser Web Speech API, with editable transcript and text fallback | Optional voice entry |
| Visual guidance | Curated references and safe predefined React/HTML components | Explain visual or functional choices |
| Delivery | Jinja2, WeasyPrint, Slack incoming webhook | Brief rendering, PDF, copy, approved Slack summary/link |
| Testing | Pytest + Playwright | Unit, integration, workflow and E2E tests |

Use a **modular monolith**, not microservices. No separate graph database, vector database, fine-tuning, multi-agent framework, or arbitrary model-generated executable UI is part of the approved V1 architecture. API/provider availability and terms must be verified at implementation time.

The builder approved the Round 3 extensions in DEC-128 through DEC-132. They add a PostgreSQL outbox and Redis cache, a typed workflow compiler and bounded simulator, conversational voice, and revision-bound Living Brief proposals and history. Section L of `IMPLEMENTATION_PLAN.md` defines the block order and acceptance gates. DEC-133 records implementation beginning on December 12 as post-window development. Managed speech activation and paid infrastructure retain their separate approval gates.

DEC-176 through DEC-179 record the intelligence and conversational upgrade. Apply migration `0013_intelligence_upgrade` before running the updated backend against PostgreSQL. DEC-182 makes upgraded conversation behavior, quality routing, eligible recommendations, and publication checks standard features with no separate rollout variable.

## 4. Functional workflow

1. **Ingest** original client text or reviewed voice transcript; preserve unchanged source.
2. **Extract** atomic, evidence-linked requirements into Confirmed / Unclear / Missing.
3. **Plan primary questions** using domain gap coverage, dependencies, and priority heuristics.
4. **Clarify interactively** using schema-driven form components, contextual help, and selectively triggered curated visuals. Persist each answer.
5. **Assemble initial brief** deterministically from structured state.
6. **Simulate virtual freelancer** by decomposing confirmed scope into provisional implementation modules, activating domain dependencies, and exploring scenarios/edge cases. Proposed modules are NOT approved scope.
7. **Clarify secondary gaps** through the same questioning/UI engine, filtered by relevance and decision ownership (client/freelancer/joint).
8. **Validate requirements** against nine ISO-inspired characteristics, with `pass`, `fail`, `unknown`, `not_applicable`; audit evidence, scope and consistency.
9. **Review/finalize** a client-editable, versioned brief, including unresolved fields marked “To be confirmed”; enable copy, PDF and user-confirmed Slack summary/link.

Allow users to defer answers and export an explicitly incomplete draft. Never block all output indefinitely due to unresolved decisions. Bound iteration counts and AI retries.

## 5. Engineering invariants

### Evidence and requirement state
- Every **Confirmed** requirement must cite client-provided source/answer evidence; **Unclear** references the ambiguous wording where available; **Missing** is a discovered decision, never a fictitious quote.
- Exact span matching checks evidence existence, **not semantic entailment**. Flag uncertain meaning for semantic verification or human review.
- Maintain atomic requirements with stable IDs and versioning. Preserve raw source and clarification history.
- Separate *explicit requirement*, *candidate gap*, *hypothesis*, and *implementation suggestion*.
- User edits and decisions must trigger relevant dependency and validation updates without silently modifying unrelated requirements.

### Orchestration and database
- LangGraph state coordinates execution; **PostgreSQL application records are authoritative**.
- Use stable project/thread IDs, checkpoints, LangGraph interrupts and resume; make resumed nodes idempotent and avoid side effects before interrupts.
- LLMs propose typed patches; backend validates and applies state changes transactionally, with optimistic version checks where needed.
- Structured answers usually update state without an LLM call. Only send relevant context to models.
- Route question scheduling through explicit eligibility rules, not raw free-form LLM routing alone.
- Primary clarification uses the DEC-077 catalog, overlapping topic groups and configurable heuristic scores after eligibility checks. Resolve catalog coverage only from current client evidence; retain unasked relevant decisions when the primary question budget is reached. Preserve resolved gap history separately from current scope (DEC-078).
- DEC-094 supersedes initial presentation limits from DEC-079. Ask at most five adaptive primary questions and three freelancer questions in one initial round. Keep client/project details optional during brief review. Preserve unresolved decisions and their evidence. The client document uses unnumbered, professional sections and plain-language unresolved items.
- DEC-108 adds a selectable slot-guided initial dialogue for new projects. Persist raw answers before lightweight NLU, select questions deterministically from versioned data, and compile all stored primary messages before simulation. Dialogue state tracks progress. Versioned evidence and requirements remain authoritative.
- DEC-125 routes all runtime model inference through Azure. The primary deployment handles intake and free-text interpretation. The reasoning deployment handles primary compilation. Preserve raw client input when a provider call fails.
- DEC-110 through DEC-115 define the post-window final MVP follow-up. Reconcile only current reviewed evidence, batch project reads by revision, keep stage leases separate from business state, and verify the exact Markdown before validated export. Apply migration `0006_workflow_stages` when starting this code against PostgreSQL.

### Virtual freelancer
- Base decomposition only on confirmed scope; generated implementation tasks are **provisional**.
- Traverse applicable domain decisions; subtract resolved decisions to identify gaps.
- Explore happy path, alternate path, failure, boundary and operational scenarios for applicable features.
- Ask client only business/scope or joint decisions; internal technical details belong to freelancer.
- Deduplicate and prioritize findings, avoid endless rabbit holes, and use the **same** secondary question engine.

### Validation
- Evaluate Necessary, Appropriate, Unambiguous, Complete, Singular, Feasible, Verifiable, Correct, Conforming.
- Report `unknown` rather than pretending missing feasibility/context evidence is a pass.
- Keep quality-of-written-requirements separate from completeness/readiness; any readiness score is heuristic and should show blockers.
- Do not silently invent acceptance criteria, deadlines, scope, budgets, or assurances of feasibility.

### Security and responsible design
- Never expose model keys or Slack webhook secrets in frontend bundles.
- Validate all model output and UI schemas; never execute generated code or untrusted HTML.
- Sanitize rich text, enforce project authorization, use unpredictable limited-permission share tokens, rate-limit sensitive actions and avoid logging confidential requests by default.
- For MVP project ownership, issue an unpredictable owner token at creation, store only its hash server-side, and require it for project reads and writes (DEC-022). Read-only share tokens in B9 are separate, scoped to one reviewed brief snapshot, non-expiring, and owner-revocable (DEC-051). Never embed the owner token in a share link.
- Invite-only deployment (DEC-197 through DEC-199) requires an active invited account for project and share routes. Private project access requires the account assignment and existing owner token. Reviewed snapshot links require the invited account and the scoped share token. Leave legacy projects unassigned until the operator assigns them individually to the seeded admin.
- The opt-in public trial (DEC-202 and DEC-203) replaces the shared demo login. An accountless project must carry the trial expiry marker and its own owner token. Public Azure OpenAI and input safety screening calls charge one PostgreSQL spend counter before transport. Keep the counter independent of expiry. DEC-207 applies Microsoft Decisions screening to public and invited submissions when the trial is enabled. Managed speech, Foundry advisory calls, and external delivery still require the existing private workflow. Apply migration `0016_public_trial` before opening the trial.
- Explain external AI processing and voice/browser limitations; respect licensing for visuals.
- Require an explicit user action before external sharing or Slack posting. Do not make automated contractual commitments.

## 6. Coding conventions and test expectations

- Python: type hints; Pydantic contracts; separate API/router, service/engine, persistence/repository, model-provider layers; Alembic migrations; explicit error handling.
- TypeScript: strict types; reusable accessible components; typed API clients; error/loading/empty states; no untrusted arbitrary component names.
- LangGraph: small nodes with typed inputs/outputs; inspectable conditional routing; bounded retries; test interrupt/resume and duplicate answer submission.
- Tests: deterministic unit tests for evidence/span checks, transitions, question eligibility, graph coverage and templates; integration tests for database/graph/API; E2E happy path plus unresolved-decision path.
- Use mocked model responses in most tests; create a small labeled test corpus with ambiguous, contradictory, complete, and incomplete website/e-commerce requests.
- Verify current dependencies and API behavior before hardcoding provider-specific assumptions.
- Maintain `.env.example`, never commit `.env`, secrets, real client briefs, or sensitive logs.

## 7. Implementation and acceptance workflow

1. Read `IMPLEMENTATION_PLAN.md` and `decisions.md`.
2. Identify the active block, dependencies, objective and explicit acceptance tests.
3. Inspect existing code before editing. Ask approval for any major architecture change **before** editing.
4. Record build decisions in `decisions.md` as they are made.
5. Implement only approved scope; add/update tests and minimal docs.
6. Run tests, note actual results, and verify the block acceptance criteria.
7. Update block status and evidence in `IMPLEMENTATION_PLAN.md`.
8. **Report the completed block to the builder** using §2.1. Do not silently roll into the next block.

Never claim unrun tests passed, fake timestamps/metrics, fabricate interviews, or claim an integration works based solely on mocks. Report limitations plainly.

## 8. Definition of done

The minimum end-to-end product can receive a request, extract traceable requirements, show confirmed/unclear/missing, ask relevant client questions, preserve answers, produce an editable and copyable brief and deliverables checklist, and label unresolved decisions. The differentiated target then adds implementation-driven freelancer review, secondary clarification and nine-criteria quality validation. PDF/share/Slack/voice polish follows only after the core workflow works reliably.

**North star:** Not the longest brief, but the clearest defensible record of what was requested, confirmed, and still requires a decision.
