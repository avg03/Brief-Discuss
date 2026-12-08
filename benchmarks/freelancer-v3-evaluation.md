# Virtual Freelancer Engine V3 evaluation

The corpus has 24 fictional client briefs with 18 development cases and six held-out cases. Labels cover evidence-backed requirements, capabilities, critical and other relevant gaps, resolved and irrelevant questions, and high-priority questions. The cases exercise policy and coverage boundaries. Most are short, and the held-out sample has six projects.

## Deterministic comparison

Both versions received the same confirmed input and the same known decision answers in the final comparison. Pending branches were excluded from the gap and selection counts. The V3 development run initially produced two unneeded shipping questions for a cash-on-delivery case. The capability matcher was corrected and regression-tested before the final comparison.

| Split and metric | V2 graph | V3 graph |
| --- | ---: | ---: |
| Development capabilities found | 8 of 24 | 24 of 24 |
| Development labeled gaps found | 9 of 36 | 36 of 36 |
| Development critical gaps covered within six questions | 2 of 14 | 14 of 14 |
| Held-out capabilities found | 0 of 8 | 8 of 8 |
| Held-out labeled gaps found | 0 of 11 | 11 of 11 |
| Held-out critical gaps covered within six questions | 0 of 3 | 3 of 3 |

The final V3 graph selected 47 labeled questions across the two splits. No selected V3 question matched a known resolved or explicitly irrelevant label. The evaluation uses exact catalog IDs. The denominators and candidate questions are available from `--details`. These figures measure this labeled corpus; they do not measure arbitrary client briefs or prove that every possible omission has been labeled.

Across both splits, local graph-only execution averaged about 0.94 ms per V2 case and 2.52 ms per V3 case. These measurements exclude HTTP and database work.

## Live model pilot

The configured Groq provider was tried with the same synthetic clinic case and model settings in each model-assisted configuration. B used V2 graph-only results for the same case.

| Configuration | Observed clinic result | Elapsed | Reported tokens |
| --- | --- | ---: | ---: |
| A · Direct LLM | One relevant question about cancellation and rescheduling, with a noncatalog ID | 2.02 s | 1,283 |
| B · V2 graph | No gaps or questions | — | — |
| C · V2 hybrid | Model call succeeded; no question survived the V2 capability filter | 2.77 s | 2,280 |
| D · Enriched graph and mapping | Four graph findings; mapping added none | 0.73 s | 2,394 |
| E · V3 task review | Four graph findings; three duplicate model questions were filtered; HTTP 429 prevented independent audit of the remaining proposal | 7.81 s | 7,030 |

The E token count covers the two completed calls. Its elapsed time includes the failed audit and provider retry. An earlier E pilot also hit HTTP 429 at the audit stage. The A question was judged relevant manually because its ID did not match the corpus taxonomy. Treat exact-ID results for open-ended model output as a lower bound on matching labeled gaps, and review unmatched questions manually.

A second run attempted all six held-out cases. A completed six calls and used 8,420 reported tokens. Its 11 questions included useful search, return-window and cancellation prompts, alongside provider-selection and design questions whose relevance was weaker. C hit HTTP 429 before a usable response. D completed four mapping calls with 9,626 reported tokens and used graph fallback for the remaining two cases. E hit HTTP 429 on its first call and used graph fallback for all six. D and E both retained the 11 labeled graph findings. These partial runs cannot establish comparative live model precision or recall.

The full-corpus live ablation, human evaluation of question clarity and resulting briefs, and a reliable estimate of model-assisted latency and novel-gap quality remain open. The offline results establish the change in graph coverage. The paired live pilot does not establish an incremental improvement from the model task review.

## Reproduce

```powershell
.\venv\Scripts\python.exe benchmarks/evaluate_freelancer.py --configuration b --split all --details
.\venv\Scripts\python.exe benchmarks/evaluate_freelancer.py --configuration v3-graph --split all --details
.\venv\Scripts\python.exe benchmarks/evaluate_freelancer.py --configuration e --split held_out --case clinic --details
```

Configurations `a`, `c`, `d`, and `e` use the configured provider and send only the selected synthetic cases. Run each against the same split and settings for a controlled comparison. The evaluator reports successful responses, fallback cases and provider-reported token samples separately. Its exact-label metrics cannot adjudicate novel findings or unsupported scope expansion; the application regression verifies that simulation itself leaves authoritative requirements unchanged.
