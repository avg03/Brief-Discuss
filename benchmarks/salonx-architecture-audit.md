# SalonX architecture audit

Block 0 · 2026-12-07

## Current flow and reusable components

The original source goes through Lite extraction and a separate evidence review. PostgreSQL stores source text, answers, requirements, evidence spans, revisions, decisions, simulations and brief snapshots. LangGraph coordinates committed question groups and automatic review. The current runtime uses the V3 NetworkX graph. The V2 catalog and simulation remain available for comparison. The PDF renderer consumes the same Markdown as the on-screen brief.

Reuse the existing raw answer, requirement, exact evidence-span and revision records. Reuse version checks, answer idempotency, question interrupts, graph eligibility and the PDF renderer.

## Findings

| Symptom | Code path and evidence |
| --- | --- |
| An answer contains several facts, but only one decision closes | `repository.submit_answer` saves one raw answer, creates one requirement from the entire reply, and records only the current rule ID. Intake has atomic extraction, but the ordinary answer path does not call it. |
| Stated service durations are asked again | `prior_decision_ids` has limited evidence patterns for graph-only decisions. The V3 duration rule recognizes uniform duration language such as “each appointment takes 30 minutes.” A verified answer listing different services and durations still triggered the duration question in the synthetic replay. |
| Privacy and analytics are buried in the PDF | `current_brief_contents` builds from requirements and stored topic links. `assemble_initial_brief` groups a confirmed item under one topic and copies its value with limited fixed replacements. In the replay, retention and analytics both survived, but only inside one launch-requirements bullet. The original report of missing facts is still unverified. |
| Generic unresolved items and repeated information | The brief adds standard placeholders for empty sections, and pending decisions come from both planner candidates and persisted decisions. Deduplication uses normalized text, so differently worded versions may survive. Separately, the document audit compares against the output of the same deterministic renderer. Matching that renderer cannot detect a fact omitted upstream or confirm semantic coverage. |
| Question budget leaves consequential gaps | V3 already filters ineligible findings, prioritizes critical blockers, and enforces three questions per group, two rounds, and six questions total. It ranks from the stored finding pool. Incomplete answers and unrecognized cross-topic resolutions can waste slots. Need a replay before attributing any individual SalonX question to ranking alone. |
| Expensive simulation reruns after clarification | Simulation fingerprints include requirements, coverage, decisions and questions. A changed fingerprint routes back through the full simulation service once the workflow advances. Existing immutable snapshots and deterministic traversal provide the integration points for a narrower refresh. |

## Baseline and limits

No SalonX source or transcript was found in the repository files or checked-in fixtures. The synthetic replay used SQLite, a booking request, one launch-criteria question and a compound answer containing booking, two named durations, data retention and analytics. It produced one requirement, resolved only launch criteria, offered the duration question again, and printed the compound answer as a single export bullet. This reproduces the mechanisms, not the original session. There were no live database or model calls and no latency measurements.

Baseline command from the project venv: `python -m pytest backend/tests/test_adaptive_questions.py backend/tests/test_freelancer_v3.py backend/tests/test_workflow_advance.py backend/tests/test_brief_presentation.py -q -p no:cacheprovider`. Result: 32 passed and 19 dependency warnings.

## Proposed implementation order

1. Add a synthetic SalonX fixture from the plan's annotated facts and expected open decisions. Derive a shared read context and experimental atomic coverage from existing rows and spans. Keep current statuses and migration history for this first stage.
2. If approved, add a batched, evidence-validated reconciliation step for compound text answers. Keep direct structured answers on the existing fast path. Verify whether durable retry and trace metadata can use current contracts before proposing any migration.
3. If approved, add bounded structured brief synthesis and independent coverage validation, with the deterministic draft as a fallback. Keep renderer responsibilities unchanged. Propose schema changes separately if required for persistent synthesis evidence or recovery.
4. Measure repeated questions, material fact coverage and unresolved classifications before changing ranks or budgets. Separate graph refresh from full model review only once reconciliation can identify which facts changed. Then evaluate the complete workflow on independent cases.

Key regressions to guard are duplicate submissions, exact evidence ranges, cross-project isolation, contradictory answers, version-stale brief approval, premature question removal, model failure, and increased clarification latency. Use the current PostgreSQL and LangGraph architecture throughout.

## Handoff after the first implementation pass

Builder approval is limited to evidence-backed reconciliation, brief synthesis, and independent coverage validation. Read `AGENTS.md`, `IMPLEMENTATION_PLAN.md` and `decisions.md` before editing. Keep PostgreSQL authoritative, keep LangGraph checkpoints and NetworkX, and seek approval before additional major architecture or schema changes. Redis is deferred by the builder.

### Implemented

- `answer_facts.py` extracts exact-span facts with conservative deterministic rules. `answer_extraction.py` can reuse the existing Lite extraction and independent support review for unrecognized compound clauses. It keeps the literal clause if proposed spans overlap, leave material words uncovered, or change numbers. `service.py` gates optional calls by authorization, current revision, question state, long-text form, and idempotency. `repository.py` and `answer_reconciliation.py` persist raw answers, facts, evidence, coverage and supported corrections or conflicts transactionally using existing records.
- `decision_coverage.py`, `freelancer_v3.py` and the V3 JSON graph consume verified coverage and exclusions. The booking confirmation channel has its own graph decision. A stated confirmation does not supply the channel. Existing secondary limits still apply.
- `brief.py` emits atomic bullets grouped by topic. `brief_synthesis.py` permits model-assisted ordering of those existing bullets within their sections only. It falls back to deterministic formatting if generation fails or the proposed order is invalid. The model has no free-form authority to add or rewrite facts. `quality_store.py` checks exported atomic fact coverage and statement inventory, and `brief_store.py` checks coverage and revision again before finalization. The PDF renderer did not change.
- The self-contained four-answer fixture is `benchmarks/salonx.json`. The tests in `backend/tests/test_salonx.py` verified 24 atomic facts, exact spans, relevant decision coverage, preserved quantities and roles, exclusions, notification-channel uncertainty, fallback, duplicate submissions, partial answers, conflicts, explicit correction, and question budget. The last full backend command was `python -m pytest backend/tests -q -p no:cacheprovider -o faulthandler_timeout=20` via the project venv. It passed 131 tests with 19 dependency warnings.

### Next work

1. Completed in DEC-088. The multi-turn retention regression verifies that the decision stays open until all three components are supplied, includes all three quotes, becomes unresolved after conflict and resolves again after explicit correction.
2. Broaden evidence-based matching with held-out wording and domains. Local recognition for relationships and plurals is narrow. Confirm that compound paraphrases preserve actors, conditions and exclusions. Check already-queued inapplicable questions and differing paraphrases across intake and later answers.
3. Exercise the normal FastAPI and browser flow against PostgreSQL and LangGraph, including restart, concurrency, and duplicate submissions. Run a live configured provider on the synthetic fixture for the semantic answer path and arrangement. Measure model calls and latency. Current checks use SQLite, stub model output, and in-memory workflow tests.
4. The synthetic `output/pdf/salonx-draft.pdf` was rendered through WeasyPrint and visually inspected on all three pages. Text inspection confirmed the three retention periods, two branches, eight employees, and the unanswered notification channel. Live owner-workspace comparison remains open.
5. Revisit broader professional rewriting only with an independent semantic check and a version-bound evidence strategy. The current constrained organization protects meaning. The original plan's incremental simulation and broader comparative evaluation also remain open. Obtain approval if either requires a major architectural or schema change.
