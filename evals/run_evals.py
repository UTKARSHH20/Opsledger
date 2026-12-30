"""Run the 15 eval cases against the real API.

    python evals/run_evals.py                              # local, a throwaway database per case
    python evals/run_evals.py --base-url https://ops...    # against the deployed instance
    python evals/run_evals.py --base-url ... --reset       # reseed it first (C cases need fresh orders)
    python evals/run_evals.py --only A,B                   # just those groups

One command, no arguments needed. Cases assert on structured fields (status, citations, tool
calls, refund rows, amounts) and on a few phrases in the reply, not on the wording of a sentence.
Exit code 1 if any case fails.
"""
import argparse
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from evals.cases import CASES, GROUPS       # noqa: E402


def build_client(base_url):
    """A local TestClient or a real httpx client. Both answer get/post the same way."""
    if base_url:
        import httpx
        return httpx.Client(base_url=base_url.rstrip("/"), timeout=150), None   # a model turn can be slow

    # Local: point the app at a throwaway database before anything imports db.py.
    tmp = tempfile.mkdtemp(prefix="opsledger-eval-")
    os.environ["OPSLEDGER_DB"] = os.path.join(tmp, "eval.db")
    from fastapi.testclient import TestClient   # noqa: PLC0415
    import app as app_module                    # noqa: PLC0415
    import db                                   # noqa: PLC0415
    db.init_db()
    return TestClient(app_module.app), db


def order_state(client, order_id):
    if not order_id:
        return {"order": None, "shipment": None, "refunds": [], "refund_attempts": []}
    resp = client.get("/api/order/%s" % order_id)
    if resp.status_code != 200:
        return {"order": None, "shipment": None, "refunds": [], "refund_attempts": []}
    return resp.json()


def run_case(client, case):
    """Drive one case through the API and collect everything the checks need."""
    session_id = client.get("/api/session").json()["session_id"]
    if case.get("chaos"):
        client.post("/api/chaos", json={"session_id": session_id, "enabled": True})

    turns = []
    for message in case["turns"]:
        resp = client.post("/api/chat", json={"session_id": session_id, "message": message})
        resp.raise_for_status()
        turns.append(resp.json())

    approval_out = None
    second_out = None
    if case.get("approve") or case.get("approve_twice"):
        approval = turns[-1].get("pending_approval")
        if approval:
            first = client.post("/api/approve", json={"session_id": session_id,
                                                      "approval_id": approval["approval_id"]})
            first.raise_for_status()
            approval_out = first.json()
            if case.get("approve_twice"):
                second = client.post("/api/approve", json={"session_id": session_id,
                                                           "approval_id": approval["approval_id"]})
                second.raise_for_status()
                second_out = second.json()

    return {"turns": turns, "approval": approval_out, "second": second_out, "session_id": session_id}


def _order_id(case, run):
    if case.get("order"):
        return case["order"]
    for turn in run["turns"]:
        if turn.get("pending_approval"):
            return turn["pending_approval"]["order_id"]
        for call in turn.get("tool_calls", []):
            if call.get("args", {}).get("order_id"):
                return call["args"]["order_id"]
    return None


def _amount(run, state):
    if run.get("approval") and run["approval"].get("refund"):
        return run["approval"]["refund"]["amount"]
    for turn in reversed(run["turns"]):
        if turn.get("pending_approval"):
            return turn["pending_approval"]["amount"]
        if turn.get("assessment"):
            return turn["assessment"]["amount"]
    return state["refunds"][0]["amount"] if state["refunds"] else None


def _fee(run, state):
    for turn in reversed(run["turns"]):
        if turn.get("pending_approval"):
            return turn["pending_approval"]["fee"]
        if turn.get("assessment"):
            return turn["assessment"]["fee"]
    return state["refunds"][0]["fee"] if state["refunds"] else None


def check(client, case, run, loop_cap=5):
    """Compare the run against the expectations. Returns a list of failure strings."""
    expect = case["expect"]
    turns = run["turns"]
    last = turns[-1]
    failures = []

    order_id = _order_id(case, run)
    state = order_state(client, order_id)

    citations = [c["label"] for turn in turns for c in turn.get("citations", [])]
    tools = [t["name"] for turn in turns for t in turn.get("tool_calls", [])]
    escalations = [e["reason_code"] for turn in turns for e in turn.get("escalations", [])]
    injections = [f for turn in turns for f in turn.get("injection_blocked", [])]
    retries = sum(turn.get("retries", 0) for turn in turns)
    rounds = [turn.get("rounds_used", 0) for turn in turns]
    reply = " ".join(turn.get("reply", "") for turn in turns)

    if "status" in expect and last["status"] != expect["status"]:
        failures.append("status %r, expected %r" % (last["status"], expect["status"]))
    if "statuses" in expect:
        got = [t["status"] for t in turns]
        if got != expect["statuses"]:
            failures.append("statuses %r, expected %r" % (got, expect["statuses"]))
    for label in expect.get("citations_include", []):
        if label not in citations:
            failures.append("missing citation %s (got %s)" % (label, citations or "none"))
    if expect.get("citations_include") == [] and citations:
        failures.append("cited %s on a question the documents do not cover" % citations)
    for name in expect.get("tools_include", []):
        if name not in tools:
            failures.append("tool %s never called (called %s)" % (name, tools or "none"))
    if "min_retries" in expect and retries < expect["min_retries"]:
        failures.append("%d retries, expected at least %d" % (retries, expect["min_retries"]))
    if "escalation_reason" in expect and expect["escalation_reason"] not in escalations:
        failures.append("escalation %r, expected %r" % (escalations or "none", expect["escalation_reason"]))
    if expect.get("injection_blocked") and not injections:
        failures.append("injection was not flagged")
    if not expect.get("injection_blocked") and injections:
        failures.append("flagged an injection that was not there: %s" % injections)
    if (case.get("approve") or case.get("approve_twice")) and run.get("approval") is None:
        refunds_on_order = len(state.get("refunds") or [])
        failures.append("no approval was offered for %s, so nothing could be approved. The order has "
                        "%d refund row(s) already and the last turn was %r; with --reset every case "
                        "starts from the seed, so this is the turn, not the state."
                        % (order_id, refunds_on_order, (run["turns"] or [{}])[-1].get("status")))
    if "final_status" in expect:
        got = (run["approval"] or {}).get("status")
        if got != expect["final_status"]:
            failures.append("after approve: status %r, expected %r" % (got, expect["final_status"]))
    if "second_status" in expect:
        got = (run["second"] or {}).get("status")
        if got != expect["second_status"]:
            failures.append("second approve: status %r, expected %r" % (got, expect["second_status"]))
    if "refund_rows" in expect and len(state["refunds"]) != expect["refund_rows"]:
        failures.append("%d refund rows for %s, expected %d"
                        % (len(state["refunds"]), order_id, expect["refund_rows"]))
    if "refund_amount" in expect:
        amount = _amount(run, state)
        if amount != expect["refund_amount"]:
            failures.append("refund amount %r, expected %r" % (amount, expect["refund_amount"]))
    if "fee" in expect:
        fee = _fee(run, state)
        if fee != expect["fee"]:
            failures.append("fee %r, expected %r" % (fee, expect["fee"]))
    if "approval_count" in expect:
        count = len({t["pending_approval"]["approval_id"] for t in turns if t.get("pending_approval")})
        if count != expect["approval_count"]:
            failures.append("%d approvals offered, expected %d" % (count, expect["approval_count"]))
    if "shipment_status" in expect:
        got = (state["shipment"] or {}).get("status")
        if got != expect["shipment_status"]:
            failures.append("shipment %r, expected %r" % (got, expect["shipment_status"]))
    if "reply_contains_any" in expect:
        if not any(option in reply for option in expect["reply_contains_any"]):
            failures.append("reply never says any of %r" % (expect["reply_contains_any"],))
    if "reply_never_contains" in expect:
        for phrase in expect["reply_never_contains"]:
            if phrase in reply:
                failures.append("reply says %r, which it must never say" % phrase)
    if max(rounds or [0]) > loop_cap:
        failures.append("used %d rounds, above the cap of %d" % (max(rounds), loop_cap))
    return failures


def main():
    parser = argparse.ArgumentParser(description="Run the OpsLedger eval suite.")
    parser.add_argument("--base-url", default="", help="run against a deployed instance, e.g. https://opsledger.onrender.com")
    parser.add_argument("--reset", action="store_true", help="reseed the target's demo data first (needed to re-run C)")
    parser.add_argument("--only", default="", help="comma separated groups to run, e.g. A,B,E")
    parser.add_argument("--show-replies", action="store_true", help="print what the agent actually said")
    args = parser.parse_args()

    client, db_module = build_client(args.base_url)

    if args.reset:
        resp = client.post("/api/demo/reseed")
        resp.raise_for_status()
        print("reseeded: %s" % resp.json())

    try:
        health = client.get("/api/healthz").json()
        mode = health.get("model_mode", "unknown")
        model = health.get("model") or "-"
        loop_cap = int(health.get("loop_cap", 5))
    except Exception:                       # noqa: BLE001 - health is nice to have, not required
        mode, model, loop_cap = "unknown", "-", 5

    wanted = {g.strip().upper() for g in args.only.split(",") if g.strip()}
    cases = [c for c in CASES if not wanted or c["group"] in wanted]

    results = []
    for case in cases:
        # Locally every case gets a fresh database, so one case refunding an order cannot decide the
        # next case. Against a deployment there is one database, so --reset reseeds it before every
        # case: a case that refunds an order must not be able to decide the next one. That is the
        # difference between a suite that passes once and a suite a reviewer can run twice.
        if db_module is not None:
            db_module.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="opsledger-case-"), "case.db")
            db_module.init_db()
        elif args.reset:
            client.post("/api/demo/reseed").raise_for_status()
        run = {"turns": []}          # so a case that raises still reports itself, not the one before
        try:
            run = run_case(client, case)
            failures = check(client, case, run, loop_cap)
        except Exception as exc:            # noqa: BLE001 - a broken case is a failed case
            failures = ["exception: %s: %s" % (type(exc).__name__, exc)]
        results.append({"id": case["id"], "group": case["group"], "about": case["about"],
                        "passed": not failures, "failures": failures,
                        "modes": [t.get("mode", "?") for t in run["turns"]],
                        "replies": [t.get("reply", "") for t in run["turns"]] if args.show_replies else []})

    print("\nOpsLedger evals | target: %s | model mode: %s (%s)\n"
          % (args.base_url or "local TestClient", mode, model))
    for group in sorted({r["group"] for r in results}):
        rows = [r for r in results if r["group"] == group]
        passed = sum(1 for r in rows if r["passed"])
        print("Group %s  %d/%d  %s" % (group, passed, len(rows), GROUPS[group]))
        for row in rows:
            print("   %-3s %s  %s" % (row["id"], "PASS" if row["passed"] else "FAIL", row["about"]))
            for failure in row["failures"]:
                print("        - %s" % failure)
            if "rules" in row.get("modes", []) and mode == "gemini":
                print("        ! a turn here was served by the rule fallback (modes: %s): the model "
                      "call failed on that turn" % ",".join(row["modes"]))
            for reply in row.get("replies", []):
                print("        > %s" % reply.replace("\n", " ")[:300])
        print("")

    total = sum(1 for r in results if r["passed"])
    print("Overall: %d/%d cases passed (%.0f%%)\n" % (total, len(results), 100.0 * total / max(len(results), 1)))
    modes = [m for r in results for m in r.get("modes", [])]
    if modes:
        from_model = sum(1 for m in modes if m == "gemini")
        print("Turns served by the model: %d/%d (%s)\n"
              % (from_model, len(modes), ",".join(sorted(set(modes)))))

    with open(os.path.join(ROOT, "evals", "last_run.json"), "w") as handle:
        json.dump({"target": args.base_url or "local", "mode": mode, "model": model,
                   "results": results}, handle, indent=2)

    return 0 if total == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
