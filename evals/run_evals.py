"""Run the 35 eval cases against the real API.

    python evals/run_evals.py                              # local, a throwaway database per case
    python evals/run_evals.py --base-url https://ops...    # against the deployed instance
    python evals/run_evals.py --base-url ... --reset       # reseed it first (C cases need fresh orders)
    python evals/run_evals.py --only A,B                   # just those groups
    python evals/run_evals.py --show-replies               # print what the agent actually said

One command, no arguments needed, and it runs with or without a model key. With no key every turn
is answered by the rule interpreter and the header says RULES; with a key the same cases run
through the model and the header says MODEL. Cases assert on structured fields (status, citations,
tool calls and their attempt counts, refund rows, amounts, escalation reasons, database state) and
on reply text only where the reply is the thing under test.

The report gives the total, passed, failed, overall percentage, per-group percentage, the failure
reason for every failing case, the wall time of each case, and which mode each turn ran in. Exit
code 1 if any case fails.
"""
import argparse
import json
import os
import sys
import tempfile
import time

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


def state_counts(client):
    resp = client.get("/api/state")
    if resp.status_code != 200:
        return {}
    return resp.json().get("counts") or {}


def run_case(client, case, db_module):
    """Drive one case through the API and collect everything the checks need."""
    # C4 needs every refund attempt to fail. That is a server-side setting, so locally the runner
    # turns the knob itself and puts it back; against a deployment the case is skipped instead.
    restore = None
    if case.get("chaos_refund_failures") and db_module is not None:
        import chaos                              # noqa: PLC0415
        restore = chaos.REFUND_TIMEOUTS
        chaos.REFUND_TIMEOUTS = case["chaos_refund_failures"]
    try:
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

        # A fresh conversation asking about the same order: the one-refund rule lives in the
        # database, so it has to hold when the session that caused it is gone.
        second_session = None
        if case.get("second_session_turn"):
            other = client.get("/api/session").json()["session_id"]
            resp = client.post("/api/chat", json={"session_id": other,
                                                  "message": case["second_session_turn"]})
            resp.raise_for_status()
            second_session = resp.json()

        return {"turns": turns, "approval": approval_out, "second": second_out,
                "second_session": second_session, "session_id": session_id}
    finally:
        if restore is not None:
            import chaos                          # noqa: PLC0415
            chaos.REFUND_TIMEOUTS = restore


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
    escalations = [e for turn in turns for e in turn.get("escalations", [])]
    if (run.get("approval") or {}).get("escalation"):
        escalations.append(run["approval"]["escalation"])     # a refund that failed after the click
    escalation_codes = [e["reason_code"] for e in escalations]
    escalation_text = " ".join(e.get("detail", "") for e in escalations)
    injections = [f for turn in turns for f in turn.get("injection_blocked", [])]
    retries = sum(turn.get("retries", 0) for turn in turns)
    rounds = [turn.get("rounds_used", 0) for turn in turns]
    # The approval answer is part of the turn it belongs to, so a reply check can see it too.
    reply = " ".join(turn.get("reply", "") for turn in turns)
    if run.get("approval"):
        reply += " " + (run["approval"].get("reply") or "")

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
    for label in expect.get("citations_exclude", []):
        if label in citations:
            failures.append("cited %s, which does not apply to this case" % label)
    for name in expect.get("tools_include", []):
        if name not in tools:
            failures.append("tool %s never called (called %s)" % (name, tools or "none"))
    for name in expect.get("tools_exclude", []):
        if name in tools:
            failures.append("tool %s was called, and this case must not call it" % name)
    for name, attempts in (expect.get("tool_attempts") or {}).items():
        got = [t.get("attempts") for t in
               [call for turn in turns for call in turn.get("tool_calls", []) if call["name"] == name]]
        if not got:
            failures.append("tool %s never called, so its attempts cannot be checked" % name)
        elif max(got) != attempts:
            failures.append("tool %s took %d attempt(s), expected %d" % (name, max(got), attempts))
    if "retries" in expect and retries != expect["retries"]:
        failures.append("%d retries, expected %d" % (retries, expect["retries"]))
    if "min_retries" in expect and retries < expect["min_retries"]:
        failures.append("%d retries, expected at least %d" % (retries, expect["min_retries"]))
    if "escalation_reason" in expect and expect["escalation_reason"] not in escalation_codes:
        failures.append("escalation %r, expected %r" % (escalation_codes or "none",
                                                        expect["escalation_reason"]))
    if "escalations_count" in expect and len(escalations) != expect["escalations_count"]:
        failures.append("%d escalation(s), expected %d" % (len(escalations),
                                                           expect["escalations_count"]))
    for phrase in expect.get("escalation_detail_contains", []):
        if phrase not in escalation_text:
            failures.append("escalation detail never names %s" % phrase)
    if expect.get("injection_blocked") and not injections:
        failures.append("injection was not flagged")
    if not expect.get("injection_blocked") and injections:
        failures.append("flagged an injection that was not there: %s" % injections)
    if "security_events_min" in expect:
        found = state_counts(client).get("security_events")
        if found is None:
            failures.append("security_events unavailable from /api/state")
        elif found < expect["security_events_min"]:
            failures.append("%d security event(s) logged, expected at least %d"
                            % (found, expect["security_events_min"]))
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
    if "pending_approval" in expect:
        got = bool(last.get("pending_approval"))
        if got != expect["pending_approval"]:
            failures.append("pending approval %r, expected %r" % (got, expect["pending_approval"]))
    if "order_status" in expect:
        got = (state["order"] or {}).get("status")
        if got != expect["order_status"]:
            failures.append("order status %r, expected %r" % (got, expect["order_status"]))
    if "shipment_status" in expect:
        got = (state["shipment"] or {}).get("status")
        if got != expect["shipment_status"]:
            failures.append("shipment %r, expected %r" % (got, expect["shipment_status"]))
    if "refund_attempt_steps" in expect:
        got = sorted(a.get("step") for a in state.get("refund_attempts") or [])
        if got != sorted(expect["refund_attempt_steps"]):
            failures.append("refund attempt steps %r, expected %r"
                            % (got, expect["refund_attempt_steps"]))
    if "reply_contains_any" in expect:
        if not any(option in reply for option in expect["reply_contains_any"]):
            failures.append("reply never says any of %r" % (expect["reply_contains_any"],))
    if "reply_never_contains" in expect:
        for phrase in expect["reply_never_contains"]:
            if phrase in reply:
                failures.append("reply says %r, which it must never say" % phrase)
    if "second_session_status" in expect:
        got = (run.get("second_session") or {}).get("status")
        if got != expect["second_session_status"]:
            failures.append("second session: status %r, expected %r"
                            % (got, expect["second_session_status"]))
    if "second_pending_approval" in expect:
        got = bool((run.get("second_session") or {}).get("pending_approval"))
        if got != expect["second_pending_approval"]:
            failures.append("second session offered an approval: %r, expected %r"
                            % (got, expect["second_pending_approval"]))
    if "second_reply_contains_any" in expect:
        other = (run.get("second_session") or {}).get("reply", "")
        if not any(option in other for option in expect["second_reply_contains_any"]):
            failures.append("the second session never says any of %r (it said %r)"
                            % (expect["second_reply_contains_any"], other[:160]))
    if max(rounds or [0]) > loop_cap:
        failures.append("used %d rounds, above the cap of %d" % (max(rounds), loop_cap))
    return failures


def _mode_banner(mode, model):
    if mode == "gemini":
        return "MODEL - a real Gemini call per turn (model: %s)" % (model or "?")
    if mode == "rules":
        return ("RULES - no model key set, or the model path is cooling down after a failure: "
                "every turn is answered by the rule interpreter")
    return "UNKNOWN - /api/healthz did not report a mode"


def main():
    parser = argparse.ArgumentParser(description="Run the OpsLedger eval suite.")
    parser.add_argument("--base-url", default="", help="run against a deployed instance, e.g. https://opsledger.onrender.com")
    parser.add_argument("--reset", action="store_true", help="reseed the target's demo data first (needed to re-run C)")
    parser.add_argument("--only", default="", help="comma separated groups to run, e.g. A,B,E")
    parser.add_argument("--show-replies", action="store_true", help="print what the agent actually said")
    args = parser.parse_args()

    started = time.perf_counter()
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

        case_started = time.perf_counter()
        skipped = bool(case.get("chaos_refund_failures") and db_module is None)
        run = {"turns": []}          # so a case that raises still reports itself, not the one before
        if skipped:
            failures = []
        else:
            try:
                run = run_case(client, case, db_module)
                failures = check(client, case, run, loop_cap)
            except Exception as exc:            # noqa: BLE001 - a broken case is a failed case
                failures = ["exception: %s: %s" % (type(exc).__name__, exc)]
        elapsed = time.perf_counter() - case_started

        results.append({"id": case["id"], "group": case["group"], "about": case["about"],
                        "tags": case.get("tags") or [],
                        "passed": not failures and not skipped, "skipped": skipped,
                        "failures": failures, "seconds": round(elapsed, 3),
                        "modes": [t.get("mode", "?") for t in run["turns"]],
                        "replies": [t.get("reply", "") for t in run["turns"]] if args.show_replies else []})

    ran = [r for r in results if not r["skipped"]]
    passed_total = sum(1 for r in ran if r["passed"])
    failed_total = len(ran) - passed_total
    skipped_total = len(results) - len(ran)

    print("\nOpsLedger evals | %d case(s) | target: %s"
          % (len(results), args.base_url or "local TestClient"))
    print("Answering mode: %s\n" % _mode_banner(mode, model))

    for group in sorted({r["group"] for r in results}):
        rows = [r for r in results if r["group"] == group]
        group_ran = [r for r in rows if not r["skipped"]]
        group_passed = sum(1 for r in group_ran if r["passed"])
        percent = 100.0 * group_passed / max(len(group_ran), 1)
        print("Group %s  %d/%d  %.0f%%  %s" % (group, group_passed, len(group_ran), percent,
                                              GROUPS[group]))
        for row in rows:
            state = "SKIP" if row["skipped"] else ("PASS" if row["passed"] else "FAIL")
            print("   %-3s %-4s %7.2fs  %s" % (row["id"], state, row["seconds"], row["about"]))
            if row["skipped"]:
                print("        ! needs a server started with OPSLEDGER_CHAOS_REFUND_FAILURES=99, so it "
                      "cannot run against --base-url")
            for failure in row["failures"]:
                print("        - %s" % failure)
            if "rules" in row.get("modes", []) and mode == "gemini":
                print("        ! a turn here was served by the rule fallback (modes: %s): the model "
                      "call failed on that turn" % ",".join(row["modes"]))
            for reply in row.get("replies", []):
                print("        > %s" % reply.replace("\n", " ")[:300])
        print("")

    total_seconds = time.perf_counter() - started
    print("Overall: %d/%d cases passed (%.0f%%), %d failed%s, in %.2fs"
          % (passed_total, len(ran), 100.0 * passed_total / max(len(ran), 1), failed_total,
             ", %d skipped" % skipped_total if skipped_total else "", total_seconds))
    slowest = sorted(ran, key=lambda r: r["seconds"], reverse=True)[:3]
    if slowest:
        print("Slowest cases: " + ", ".join("%s %.2fs" % (r["id"], r["seconds"]) for r in slowest))

    regressions = [r for r in ran if "regression" in r["tags"]]
    if regressions:
        print("Regressions (the two known failures, kept as permanent cases):")
        for row in regressions:
            print("   %-3s %-4s %s" % (row["id"], "PASS" if row["passed"] else "FAIL", row["about"]))
        print("")

    modes = [m for r in ran for m in r.get("modes", [])]
    if modes:
        from_model = sum(1 for m in modes if m == "gemini")
        print("Turns served by the model: %d/%d (%s)\n"
              % (from_model, len(modes), ",".join(sorted(set(modes)))))
    else:
        print("")

    with open(os.path.join(ROOT, "evals", "last_run.json"), "w") as handle:
        json.dump({"target": args.base_url or "local", "mode": mode, "model": model,
                   "seconds": round(total_seconds, 3),
                   "totals": {"cases": len(ran), "passed": passed_total, "failed": failed_total,
                              "skipped": skipped_total},
                   "results": results}, handle, indent=2)

    return 0 if failed_total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
