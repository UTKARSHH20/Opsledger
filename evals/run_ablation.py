"""The retrieval study: TF-IDF, semantic, hybrid, hybrid with reranking, on the labelled set.

    python evals/run_ablation.py                 # table, plus a chart if matplotlib is installed
    python evals/run_ablation.py --k 5           # score the top 5 instead of the top 3
    python evals/run_ablation.py --chart out.png

This is a retrieval study, not a conversation study: it calls the retrieval functions directly and
scores what they return against hand-written labels. It makes no model call, so it needs no key and
no quota, and it runs in under a second.

What is measured, for every configuration:
  hit@1              the section that answers the question came back first
  hit@k              it came back in the top k at all
  precision@k        share of the returned sections that are correct (one label per question, so
                     this is 1/k when the right one is in the list and 0 when it is not)
  MRR                mean of 1/rank of the first correct section
  citation accuracy  the citation an answer built from the top section would carry is right, which
                     is hit@1 by another name, reported separately because it is the number that
                     decides whether an answer is defensible
  latency            the retrieval call itself, including the query embedding for the vector
                     configurations, as average, p50 and p95
"""
import argparse
import json
import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import retrieval                          # noqa: E402
from evals.retrieval_labelled import QUESTIONS   # noqa: E402


def configs():
    """name -> (callable(query, k) -> chunks, whether supersession applies)."""
    def tfidf(query, k):
        return retrieval.search(query, k)["chunks"]

    def tfidf_no_supersede(query, k):
        return retrieval.search(query, k)["chunks"]

    def semantic(query, k):
        return retrieval.search_semantic(query, k)["chunks"]

    def hybrid_no_rerank(query, k):
        return retrieval.search_hybrid(query, k, rerank=False)["chunks"]

    def hybrid(query, k):
        return retrieval.search_hybrid(query, k, rerank=True)["chunks"]

    return [
        ("tfidf (fallback)", tfidf, True),
        ("tfidf, no supersession", tfidf_no_supersede, False),
        ("semantic (local vectors)", semantic, True),
        ("hybrid, no rerank", hybrid_no_rerank, True),
        ("hybrid + rerank", hybrid, True),
    ]


def run_one(call, query, k, supersede):
    """One query: the chunks, and how long the retrieval took."""
    started = time.perf_counter()
    chunks = call(query, k)
    if supersede:
        result = retrieval.apply_supersession({"chunks": chunks})
        chunks = result["chunks"]
    elapsed = (time.perf_counter() - started) * 1000.0
    return [c["label"] for c in chunks], elapsed


def score(call, supersede, k):
    hits1 = hitsk = precision = mrr = 0.0
    latencies = []
    misses = []
    for query, expected in QUESTIONS:
        labels, elapsed = run_one(call, query, k, supersede)
        latencies.append(elapsed)
        if labels and labels[0] in expected:
            hits1 += 1
        if any(label in expected for label in labels):
            hitsk += 1
        precision += sum(1 for label in labels if label in expected) / float(max(len(labels), 1))
        for rank, label in enumerate(labels, start=1):
            if label in expected:
                mrr += 1.0 / rank
                break
        else:
            misses.append((query, expected[0], labels[0] if labels else "-"))
    n = float(len(QUESTIONS))
    ordered = sorted(latencies)

    def pct(p):
        if len(ordered) == 1:
            return ordered[0]
        rank = (len(ordered) - 1) * p / 100.0
        low, high = int(rank), min(int(rank) + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)

    return {
        "hit@1": hits1 / n, "hit@k": hitsk / n, "precision@k": precision / n, "mrr": mrr / n,
        "latency_avg_ms": statistics.fmean(latencies), "latency_p50_ms": pct(50),
        "latency_p95_ms": pct(95), "misses": misses,
    }


def chart(results, k, path):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:                  # noqa: BLE001 - the table is the requirement
        print("(no chart: %s)" % exc)
        return None
    names = list(results)
    fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4.2))
    series = [("hit@1", "#2450d8"), ("hit@k", "#7f9cf5"), ("precision@k", "#0f7a4f")]
    width = 0.26
    for i, (key, colour) in enumerate(series):
        values = [results[name][key] for name in names]
        left.bar([x + i * width for x in range(len(names))], values, width, label=key, color=colour)
    left.set_xticks([x + width for x in range(len(names))])
    left.set_xticklabels(names, rotation=18, ha="right", fontsize=8)
    left.set_ylim(0, 1)
    left.set_ylabel("score")
    left.set_title("Retrieval quality on %d labelled questions, top %d" % (len(QUESTIONS), k))
    left.legend(fontsize=8)
    left.grid(axis="y", alpha=0.25)

    p50 = [results[name]["latency_p50_ms"] for name in names]
    p95 = [results[name]["latency_p95_ms"] for name in names]
    right.bar([x - 0.18 for x in range(len(names))], p50, 0.36, label="p50", color="#2450d8")
    right.bar([x + 0.18 for x in range(len(names))], p95, 0.36, label="p95", color="#9a5b00")
    right.set_xticks(range(len(names)))
    right.set_xticklabels(names, rotation=18, ha="right", fontsize=8)
    right.set_ylabel("ms")
    right.set_title("Retrieval latency")
    right.legend(fontsize=8)
    right.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    return path


def main():
    parser = argparse.ArgumentParser(description="Compare retrieval configurations.")
    parser.add_argument("--k", type=int, default=3, help="how many sections to score (default 3)")
    parser.add_argument("--chart", default=os.path.join(ROOT, "evals", "ablation_chart.png"))
    parser.add_argument("--misses", action="store_true", help="print every miss, with what came first")
    args = parser.parse_args()

    print("\nOpsLedger retrieval study | %d labelled questions | top %d"
          % (len(QUESTIONS), args.k))
    status = __import__("embeddings").status()
    print("vectors: %s (%s), %s dimensions, %s sections\n"
          % (status["provider"], status["model"], status["dim"], status["sections"]))

    header = "%-26s %7s %7s %12s %7s %9s %9s %9s" % (
        "configuration", "hit@1", "hit@%d" % args.k, "precision@%d" % args.k, "MRR",
        "avg ms", "p50 ms", "p95 ms")
    print(header)
    print("-" * len(header))

    results = {}
    for name, call, supersede in configs():
        row = score(call, supersede, args.k)
        results[name] = row
        print("%-26s %7.3f %7.3f %12.3f %7.3f %9.3f %9.3f %9.3f"
              % (name, row["hit@1"], row["hit@k"], row["precision@k"], row["mrr"],
                 row["latency_avg_ms"], row["latency_p50_ms"], row["latency_p95_ms"]))

    if args.misses:
        print("\nMisses at rank 1, by configuration:")
        for name in results:
            print("\n%s" % name)
            for query, expected, got in results[name]["misses"]:
                print("   want %-24s got %-24s  %s" % (expected, got, query[:70]))

    print("\nRead it as: hit@1 is the citation an answer would carry, so it is the number that decides")
    print("whether an answer is defensible. precision@%d cannot exceed %.2f with one label per"
          % (args.k, 1.0 / args.k))
    print("question. Latency is the retrieval call only, and the vector configurations include the")
    print("query embedding: one embed per question, no document embedding at request time.\n")

    path = chart(results, args.k, args.chart)
    out = os.path.join(ROOT, "evals", "ablation_results.json")
    with open(out, "w") as handle:
        json.dump({"k": args.k, "questions": len(QUESTIONS), "vectors": status,
                   "results": {name: {k: v for k, v in row.items() if k != "misses"}
                               for name, row in results.items()}}, handle, indent=2)
    print("written: %s%s" % (out, ", %s" % path if path else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
