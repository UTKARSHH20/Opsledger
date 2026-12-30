"""Check the Gemini path end to end without spending a key.

    python evals/test_model_wiring.py

httpx.post is replaced with a fake that returns the same shape Gemini returns, so this proves
the request the app builds, the function-call loop, the function-response round trip and the
citation filter all work. It does not prove Google's servers are reachable; only a real key
does that.
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="opsledger-wiring-")
os.environ["OPSLEDGER_DB"] = os.path.join(_TMP, "wiring.db")
os.environ["GEMINI_API_KEY"] = "test-key-not-a-real-one"   # makes gemini.enabled() true

import gemini      # noqa: E402
import db          # noqa: E402

db.init_db()

SENT = []


def _reply(parts):
    return {"candidates": [{"content": {"parts": parts}}]}


class FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def fake_post(url, headers=None, timeout=None, **kwargs):
    body = kwargs["json"]
    SENT.append({"url": url, "headers": headers, "body": body})
    flat = json.dumps(body["contents"])

    if "functionResponse" not in flat:
        return FakeResponse(_reply([
            {"text": "Let me look that up.", "thought": True},
            {"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}},
        ]))
    if '"check_refund_eligibility"' not in flat:
        return FakeResponse(_reply([
            {"functionCall": {"name": "check_refund_eligibility",
                              "args": {"order_id": "ORD-1007", "reason": "changed my mind"}}},
        ]))
    return FakeResponse(_reply([
        {"text": "Order ORD-1007 is inside the 30 day window [REFUND-POLICY \u00a73] and a 10% "
                 "restocking fee applies [ADDENDUM-2026-03-01 \u00a72], so the refund is 1800. "
                 "See also [MADE-UP-DOC \u00a79]."},
    ]))


gemini.httpx.post = fake_post

import agent      # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(("PASS  " if condition else "FAIL  ") + name + (("  -- " + str(detail)) if not condition else ""))
    if not condition:
        failures.append(name)


session = agent.Session()
out = agent.run_turn(session, "Refund ORD-1007 please")

check("three model calls made", len(SENT) == 3, len(SENT))
check("endpoint is generateContent", all(":generateContent" in s["url"] for s in SENT), SENT[0]["url"] if SENT else None)
check("api key travels in a header, not the url", SENT and SENT[0]["headers"].get("x-goog-api-key") == "test-key-not-a-real-one")
check("tools are declared on every call", all("functionDeclarations" in json.dumps(s["body"].get("tools", [])) for s in SENT))
check("system instruction is sent", "systemInstruction" in SENT[0]["body"])
check("function results go back to the model", any("functionResponse" in json.dumps(s["body"]["contents"]) for s in SENT))
check("loop stopped on the model's text", out["status"] == "awaiting_approval", out["status"])
check("the amount came from the rules engine", (out["assessment"] or {}).get("amount") == 1800, out["assessment"])
check("the answer keeps a real citation", any(c["label"] == "ADDENDUM-2026-03-01 \u00a72" for c in out["citations"]), out["citations"])
check("an invented citation is dropped", "MADE-UP-DOC" not in out["reply"], out["reply"][-80:])

print("\n%d checks, %d failed" % (10, len(failures)))
sys.exit(1 if failures else 0)
