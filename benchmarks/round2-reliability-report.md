# Round 2 pipeline implementation report

## Execution and contracts

The backend persists the original intake or reply, reviews proposed facts against
the source message, and stores exact evidence with each accepted requirement.
The review can recover omitted facts and split compound clauses. Fact metadata
retains semantic type, value, conditions, and unresolved aspects. Catalog and
graph decision IDs link to versioned requirements. Raw messages and earlier
evidence remain available for owner review.

Earlier builds used a model to reorder existing Markdown and checked the result
against the same assembler. The upgraded path builds a revision-bound context,
selects material open decisions, and asks for a structured brief with cited
bullets and project-specific headings. Deterministic checks run before an
independent model reviews the actual candidate and original conversation. A
failed review can trigger one correction and a second verification. For an
omitted supported fact, the correction writes the exact evidence to the
authoritative records before rebuilding the brief.

Markdown remains the immutable delivery snapshot. The existing quality JSON
stores the document, audit, fallback and correction outcomes, snapshot ID,
context fingerprint, and content digest. PostgreSQL records, LangGraph, and
NetworkX remain in use. No database migration is required. The question budget
and adaptive early stopping stay at five primary and three Freelancer questions.

## Verification and measurement

- Baseline command was `python -m pytest backend/tests -q -p no:cacheprovider -o faulthandler_timeout=20`, with provider credentials disabled. It passed 146 tests in 11.55 seconds. The equivalent upgraded suite passed 149 tests in 8.50 seconds. These timings are for test suites, not provider or client workflow latency.
- The final focused run used `python -m pytest backend/tests/test_pipeline_reliability.py -q -p no:cacheprovider --durations=1`. All three cases passed. The photography replay through the owner handlers took 4.34 seconds with SQLite, stubbed provider responses, and real PDF rendering. It recorded two intake, two synthesis, and two verifier invocations. The latter two counts include one correction cycle. No provider transport latency was measured.
- `npm run build` passed in the frontend. The evaluation runner CLI and scoring contract passed a smoke check. No golden dataset was executed.

## Operating behavior and limits

The normal brief route returns the backend validation status. Use
`GET /api/projects/{id}/brief/pdf` for a labeled draft or
`GET /api/projects/{id}/brief/pdf?mode=final` for an explicitly finalized
snapshot with a passing audit for the current source state. A missing, failed,
partial, or stale audit cannot authorize final export.

The normal path replaces existing model slots. Broader source review and
document context can increase token use, and the correction path can use an
additional synthesis and verification call. Full latency and token comparisons
require live provider and PostgreSQL replay. When evidence exceeds the
verification budget, the backend retains an unvalidated draft. Independent
semantic review can still miss meaning errors, and corrections are limited to
supported adjustments accepted by the backend. Broader cross-domain accuracy
requires the external evaluation.

Use [the fixture scoring interface](reliability-evaluation.md) with the
externally supplied fixtures and observations from replay. Semantic judgments
are reported separately from deterministic matches.
