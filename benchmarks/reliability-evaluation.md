# Round 2 reliability evaluation

Run `python benchmarks/evaluate_reliability.py fixtures.json observations.json`.
Both files contain arrays. Use the same unique case `id` in each file.

Each externally authored fixture holds `initial_request`, `clarification_answers`
(question and answer pairs), `expected_atomic_facts` (objects with `text` and optional
`state`), `expected_decisions` (decision ID to expected state or value),
`expected_outstanding_decision_ids`, `critical_brief_facts`,
`prohibited_claims`, and `expected_validation_status`. The request and answers
are replay inputs. Record observations by running them through the app, then
exporting the observed facts, decisions, outstanding IDs, brief and audit.

Each observation holds `facts` (objects with `text` and `state`), `decisions`
(decision ID to observed state or value), `outstanding_decision_ids`,
`brief_text`, and `validation_status`. Optionally record `primary_questions`,
`freelancer_questions`, `question_count`, `model_calls`, `transport_attempts`,
`tokens`, and `latency_ms`. Omit unavailable measurements.

Coverage and prohibited phrase matching normalize text and are deterministic.
Semantic judgments can be supplied separately in `semantic_assessment` with
`method`, `unsupported_claim_count`, and `duplication_count`. Those values
are unavailable unless an evaluator supplied them. Aggregates are case means
with the measured case count per metric. No thresholds or golden data are bundled.
