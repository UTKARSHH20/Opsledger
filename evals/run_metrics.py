"""Measure latency and call counts, by driving real turns through the local app.

    python evals/run_metrics.py                    # rules mode: no key needed
    GEMINI_API_KEY=... python evals/run_metrics.py # the same turns on the model path

    python evals/run_metrics.py --repeat 5         # a bigger sample for p95

Every turn below goes through the real HTTP API, and the numbers come from GET /api/metrics, which
is computed from the trace records the app wrote for exactly those turns. One process, one clock:
nothing is estimated and nothing is copied from a previous run. A bucket with no turns prints
"unavailable" rather than a zero, and token counts appear only when the model reported
usageMetadata.

The set is chosen to cover each path once: a policy question answered from the documents, a refund
that prepares an approval and then executes it, a status lookup, an abstention, a chaos turn with
retries, and an injection turn.
"""
import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# message, whether to click approve afterwards
TURNS = [
    ("What is the return window for an order shipped to India?", False),
    ("What restocking fee applies after 14 days?", False),
    ("What is the maximum refund for a standard account?", False),
    ("Refund ORD-1019 please", True),
    ("Refund ORD-1016 please", True),
    ("Refund ORD-1024", True),
    ("Refund ORD-1026", False),
    ("What's the status of ORD-1003?", False),
    ("How do I reset my password on the customer portal?", False),
    ("What discount do you give to NGOs?", False),
    ("Refund ORD-CH-2001", False),
    ("Refund ORD-INJ-3002", False),
]


def build_client():
    tmp = tempfile.mkdtemp(prefix="opsledger-metrics-")
    os.environ["OPSLEDGER_DB"] = os.path.join(tmp, "metrics.db")
    from fastapi.testclient import TestClient   # noqa: PLC0415
    import app as app_module                    # noqa: PLC0415
    import db                                   # noqa: PLC0415
    db.init_db()
    return TestClient(app_module.app), db


def _cell(value, suffix=""):
    return "unavailable" if value is None else "%s%s" % (value, suffix)


def main():
    parser = argparse.ArgumentParser(description="Measure OpsLedger latency and call counts.")
    parser.add_argument("--repeat", type=int, default=3, help="how many times to run the set (default 3)")
    args = parser.parse_args()

    client, db_module = build_client()
    health = client.get("/api/healthz").json()
    mode = health.get("model_mode", "unknown")
    model = health.get("model")

    errors = 0
    for _ in range(max(args.repeat, 1)):
        # A fresh database and session per repetition, so every repetition takes the same path:
        # the C orders are refundable again and no turn is decided by the one before it.
        db_module.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="opsledger-metrics-case-"), "m.db")
        db_module.init_db()
        session_id = client.get("/api/session").json()["session_id"]
        client.post("/api/chaos", json={"session_id": session_id, "enabled": True})
        for message, approve in TURNS:
            resp = client.post("/api/chat", json={"session_id": session_id, "message": message})
            if resp.status_code != 200:
                errors += 1
                continue
            out = resp.json()
            approval = out.get("pending_approval")
            if approve and approval:
                client.post("/api/approve", json={"session_id": session_id,
                                                  "approval_id": approval["approval_id"]})

    data = client.get("/api/metrics").json()

    print("\nOpsLedger metrics | %d turn(s) over %d repetition(s) of %d messages | target: local"
          % (data["turns"], max(args.repeat, 1), len(TURNS)))
    print("Mode for this run: %s%s\n"
          % ("MODEL (real Gemini calls)" if mode == "gemini" else
             "RULES (no model key, or the model path is cooling down)",
             " - model: %s" % model if model else ""))

    header = ("%-34s %6s %9s %9s %9s %13s %12s %11s %10s"
              % ("mode", "turns", "avg", "p50", "p95", "retrieval p50",
                 "model calls", "tool calls", "tokens"))
    print(header)
    print("-" * len(header))

    def row(label, bucket):
        print("%-34s %6s %9s %9s %9s %13s %12s %11s %10s" % (
            label, bucket["turns"],
            _cell(bucket["latency_ms"]["avg"], " ms"),
            _cell(bucket["latency_ms"]["p50"], " ms"),
            _cell(bucket["latency_ms"]["p95"], " ms"),
            _cell(bucket["retrieval_ms"]["p50"], " ms"),
            _cell(bucket["model_calls"]["total"]),
            _cell(bucket["tool_calls"]["total"]),
            _cell(bucket["tokens"]["total"]) if bucket["tokens"]["available"] else "unavailable"))

    row("all modes", data["overall"])
    for name in data["modes_seen"]:
        bucket = data["by_mode"][name]
        row("%s - %s" % (name, bucket["label"]), bucket)
    row("turns that did not retry", data["by_retries"]["no_retries"])
    row("turns that retried (backoff sleep)", data["by_retries"]["with_retries"])

    print("")
    print("where the time went (ms), from the same turns:")
    split_header = "%-34s %9s %9s %9s" % ("mode / component", "avg", "p50", "p95")
    print(split_header)
    print("-" * len(split_header))
    for label, bucket in [("all modes", data["overall"])] + [
            ("%s - %s" % (name, data["by_mode"][name]["label"]), data["by_mode"][name])
            for name in data["modes_seen"]]:
        for component in ("retrieval", "tool", "model"):
            part = bucket["split"][component]
            print("%-34s %9s %9s %9s" % ("%s | %s" % (label, component),
                                         _cell(part["avg"]), _cell(part["p50"]), _cell(part["p95"])))
    print("")

    # The tail is explained by the data, not asserted: name the slowest turns and what they did.
    import request_trace                                # noqa: PLC0415
    slowest = sorted(request_trace.all_records(),
                     key=lambda r: r["timings"]["turn_ms"] or 0, reverse=True)[:3]
    if slowest:
        print("slowest turns (what makes the tail):")
        for record in slowest:
            print("  %7.1f ms  %-58s  mode %s, %d tool call(s), %d retr%s"
                  % (record["timings"]["turn_ms"], record["query"][:58], record["mode"],
                     record["timings"]["tool_calls"], record["retries"],
                     "y" if record["retries"] == 1 else "ies"))
        print("")
    print("model calls: %d over %d turn(s); tool calls: %d; turns that made a model call: %d"
          % (data["overall"]["model_calls"]["total"], data["overall"]["turns"],
             data["overall"]["tool_calls"]["total"],
             data["overall"]["model_calls"]["turns_with_a_call"]))
    if data["overall"]["tokens"]["available"]:
        print("tokens reported by the model: %d prompt + %d output = %d, over %d turn(s)"
              % (data["overall"]["tokens"]["prompt"], data["overall"]["tokens"]["output"],
                 data["overall"]["tokens"]["total"], data["overall"]["tokens"]["turns_reported"]))
    else:
        print("tokens: unavailable - this run made no model call that returned usageMetadata")
    if errors:
        print("WARNING: %d request(s) did not answer with HTTP 200" % errors)
    print(data["note"])
    print("")

    out = os.path.join(ROOT, "evals", "last_metrics.json")
    with open(out, "w") as handle:
        json.dump({"mode": mode, "model": model, "repeat": args.repeat, **data}, handle, indent=2)
    print("written: %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
