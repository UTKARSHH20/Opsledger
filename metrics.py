"""Latency and call counts, computed from the turn records in request_trace.

Every number here comes from a turn that actually ran in this process. A bucket with no turns
reports None, and the caller prints "unavailable": nothing is estimated, and a missing token count
is not a zero.

Percentiles are linear-interpolated over the observed values (the usual definition: p50 of an even
sample sits halfway between the two middle values).
"""
import math

from request_trace import all_records

MODE_LABELS = {
    "gemini": "model (gemini)",
    "rules": "rule fallback",
    "code": "code guard, no model call",
}


def _percentile(values, p, digits=1):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), digits)
    rank = (len(ordered) - 1) * (p / 100.0)
    low, high = int(math.floor(rank)), int(math.ceil(rank))
    if low == high:
        return round(float(ordered[low]), digits)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (rank - low), digits)


def _mean(values, digits=1):
    return round(sum(values) / float(len(values)), digits) if values else None


def _bucket(records):
    turns = len(records)
    latency = [r["timings"]["turn_ms"] for r in records if r["timings"]["turn_ms"] is not None]
    retrieval = [r["timings"]["retrieval_ms"] for r in records
                 if r["timings"]["retrieval_ms"] is not None]
    tool = [r["timings"].get("tool_ms") for r in records if r["timings"].get("tool_ms") is not None]
    model_calls = [r["timings"]["model_calls"] for r in records]
    tool_calls = [r["timings"]["tool_calls"] for r in records]
    model_ms = [r["timings"]["model_ms"] for r in records if r["timings"]["model_calls"]]
    tokens = [r["tokens"] for r in records if r.get("tokens")]

    return {
        "turns": turns,
        "latency_ms": {"avg": _mean(latency), "p50": _percentile(latency, 50),
                       "p95": _percentile(latency, 95),
                       "max": round(max(latency), 1) if latency else None},
        "retrieval_ms": {"avg": _mean(retrieval, 2), "p50": _percentile(retrieval, 50, 2),
                         "p95": _percentile(retrieval, 95, 2)},
        # Where the time went, in the same units and from the same turns: retrieval is the search,
        # tool is every tool call in the turn, model is every model call. The three do not add up to
        # the turn latency, because the turn also does work of its own (the guards, the wording
        # checks, the citation filter).
        "split": {
            "retrieval": {"avg": _mean(retrieval, 2), "p50": _percentile(retrieval, 50, 2),
                          "p95": _percentile(retrieval, 95, 2)},
            "tool": {"avg": _mean(tool, 2), "p50": _percentile(tool, 50, 2),
                     "p95": _percentile(tool, 95, 2)},
            "model": {"avg": _mean(model_ms, 2), "p50": _percentile(model_ms, 50, 2),
                      "p95": _percentile(model_ms, 95, 2)},
        },
        "model_calls": {"total": sum(model_calls), "avg_per_turn": _mean(model_calls),
                        "turns_with_a_call": sum(1 for n in model_calls if n)},
        "embed_calls": sum(1 for r in records if (r.get("retrieval") or {}).get("method") != "tfidf"),
        "tool_calls": {"total": sum(tool_calls), "avg_per_turn": _mean(tool_calls)},
        "model_ms": {"avg": _mean(model_ms), "p50": _percentile(model_ms, 50),
                     "p95": _percentile(model_ms, 95)},
        "tokens": {
            "available": bool(tokens),
            "prompt": sum(t["prompt"] for t in tokens) if tokens else None,
            "output": sum(t["output"] for t in tokens) if tokens else None,
            "total": sum(t["total"] for t in tokens) if tokens else None,
            "turns_reported": len(tokens),
        },
    }


def summarise(records=None):
    """Overall, then per mode, so a rules run and a model run are never averaged together."""
    records = list(all_records() if records is None else records)
    by_mode = {}
    for mode in sorted({r["mode"] for r in records if r["mode"]}):
        by_mode[mode] = _bucket([r for r in records if r["mode"] == mode])
        by_mode[mode]["label"] = MODE_LABELS.get(mode, mode)

    modes = sorted(by_mode)
    # A turn that retried slept on purpose (tools.BACKOFF_BASE), so the tail is separated from the
    # ordinary turns rather than averaged into them.
    clean = [r for r in records if not r["retries"]]
    retrying = [r for r in records if r["retries"]]
    return {
        "turns": len(records),
        "overall": _bucket(records),
        "by_mode": by_mode,
        "by_retries": {"no_retries": _bucket(clean), "with_retries": _bucket(retrying)},
        "modes_seen": modes,
        "note": ("latency is one turn, measured inside the app: retrieval + tools + wording. These "
                 "numbers come from the in-process test client, so a deployed run adds the network "
                 "and any cold start. Token counts appear only when the model returned "
                 "usageMetadata; on the rules path they are unavailable, not zero."),
    }
