# Retrieval, grounding, the trace view, the metrics and the evals

Six additions, all of them either read-only or a documented layer with its own tests. Nothing here
was measured by estimate: every number in this file came from a command in the last section.

## 1. Hybrid retrieval, and the addendum fix

`retrieval.search()` is unchanged: TF-IDF over sections, still the fallback. `retrieval.retrieve()`
is the one entry point the agent calls now, and it does four things:

1. picks the mode from `OPSLEDGER_RETRIEVAL` (`hybrid` by default, or `semantic`, or `tfidf`);
2. for hybrid, combines the keyword score (0.65) with a vector similarity (0.35);
3. reranks the best 8 candidates on phrase overlap, which is a signal a bag of words cannot see:
   "return window" in that order beats the same two words apart;
4. falls back to `search()` with the reason recorded if the vectors are missing or the query cannot
   be embedded. The result says `method`, `fallback` and `fallback_reason`, and the trace shows all
   three, so a fallback is visible rather than silent.

**The document vectors are precomputed and committed** as `data/section_embeddings.json` (47
sections). At query time only the question is embedded. `scripts/build_embeddings.py` writes the
file; nothing else does.

**The provider is fixed by the file.** Two embedding spaces have no relationship, so a question must
be embedded by whatever built the document vectors. The committed file was built with
`local-hash`: signed hashed features (words, word pairs, 4-grams) in 256 dimensions, deterministic,
no key, no network. It is a stand-in for Gemini's embeddings, not a neural model, and it is what the
numbers below were measured with because there was no key available to build anything else. To use
Gemini's embeddings:

```
python scripts/build_embeddings.py --probe              # which embedding model names answer
GEMINI_API_KEY=... python scripts/build_embeddings.py --provider gemini
python evals/run_ablation.py                            # measure the change before claiming it
```

**The addendum fix.** `REFUND-POLICY §5` still says 15% and still ranked first for a question about
the fee, so a general question answered with a replaced figure. `policy.SUPERSEDED_BY` records that
`ADDENDUM-2026-03-01 §2` replaces it, and `retrieval.apply_supersession()` swaps the stale section
for the one in force, keeping its position and its score so the citation stays honest. Case A8
covers it: before the fix the reply quoted both 15% and 10%, after it quotes 10% with the addendum
only.

## 2. Grounding verification

`grounding.py` runs on every reply before it is shown. Deterministic code, no second model, five
checks: `citation_exists`, `citation_supported`, `currency_matches`, `amount_consistent`,
`claim_supported`. A failure means the reply is not shown: the turn escalates with
`grounding_failed` and the failed check named, and the trace records the whole report.

`python evals/test_grounding.py` tests each check on its own, then drives two real turns with a bad
reply planted where the wording comes from, because the real code never produces one. 19 checks.

Note on what it catches in practice: the wording guards (`_drop_foreign_money`, `_clean_citations`)
already repair most of what grounding checks for, so end to end the failure that reaches grounding
is an invented amount. That layering is deliberate, and the unit tests cover both levels.

## 3. The trace view: `/trace`

One record per turn, written from values the turn already produced, with the call wrapped so a
trace bug can never break a reply. It shows the query; the retrieved sections with their method and
their keyword, semantic and rerank scores; which interpreter answered; the plan; every tool call
with arguments, attempts and result; the approval and whether a human clicked it; the checks that
fired in code; the grounding report; the final reply and the reply before the wording checks; the
escalation reason; and the timings split into retrieval, tools and model.

No keys, no environment variables, no untrusted field text: tool results go through an allowlist.

## 4. Metrics: `/api/metrics` and `python evals/run_metrics.py`

Average, p50 and p95 latency, split by mode and split into retrieval, tool and model time. Model
call counts, embedding call counts, tool call counts. Tokens only when the model returned
`usageMetadata`; otherwise `unavailable`, never zero and never estimated. Cost is not reported at
all: the response carries token counts, not a price, and a price table would be a guess.

Turns that retried are reported separately, because their latency is a deliberate backoff sleep.

## 5. The retrieval study: `python evals/run_ablation.py`

44 hand-labelled questions, one correct section each, scored against five configurations. It calls
the retrieval functions directly, so it makes no model call, needs no key, and runs in under a
second. Reports hit@1, hit@k, precision@k, MRR and retrieval latency (including the query embedding
for the vector configurations), plus a chart.

## 6. The evals: 36 cases, 7 in each group and 8 in A

`python evals/run_evals.py`. One command, no arguments, works with or without a key, and says which
mode it used. A8 is the addendum case; B6 and B7 are the two regressions, tagged and listed
separately in the report.

## Commands

```
python evals/run_evals.py            # 36 cases, exit 1 on a failure
python evals/run_metrics.py          # latency and call counts, split by mode and component
python evals/run_ablation.py         # the retrieval study, table plus chart
python evals/test_grounding.py       # the grounding layer, check by check
python evals/test_model_wiring.py    # the function-call loop, no key needed
python scripts/build_embeddings.py   # rebuild the section vectors
```
