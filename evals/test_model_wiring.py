"""Check the Gemini path end to end without spending a key.

    python evals/test_model_wiring.py

httpx.post is replaced with a fake that answers in the shape Gemini answers in, so this proves the
request the app builds, the function-call loop, the function-response round trip, the thought
signature round trip and the citation filter. It does not prove Google's servers are reachable;
only a real key does that.

The function-call parts below mirror the documented shape of a Part (functionCall plus an opaque
thoughtSignature). They are written from the API reference, not recorded from a live response,
because no key was available when this was written. If you have one, `python - <<` a call and paste
the real part in here; the assertions do not change.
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
SCRIPT = []          # what the next model responses should be


class FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _reply(parts):
    return {"candidates": [{"content": {"parts": parts}}]}


def fake_post(url, headers=None, timeout=None, **kwargs):
    body = kwargs["json"]
    SENT.append({"url": url, "headers": headers, "body": body})
    flat = json.dumps(body["contents"])
    # Answer from the script: the first response that has not been used and that matches whether a
    # function result is already in the conversation.
    for step in SCRIPT:
        if step["when"] == ("after_result" if "functionResponse" in flat else "first") and not step.get("used"):
            step["used"] = True
            return FakeResponse(_reply(step["parts"]))
    return FakeResponse(_reply([{"text": "fallback answer [REFUND-POLICY \u00a73]"}])) 


gemini.httpx.post = fake_post

import agent      # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(("PASS  " if condition else "FAIL  ") + name + (("  -- " + str(detail)) if not condition else ""))
    if not condition:
        failures.append(name)


def run(script):
    """Run one turn against a scripted model and return the request bodies it sent."""
    global SCRIPT
    SENT.clear()
    SCRIPT = [dict(step, used=False) for step in script]
    gemini._last_error = None
    gemini._last_error_at = 0
    gemini._failures = 0
    gemini._quota_until = 0
    session = agent.Session()
    out = agent.run_turn(session, "Refund ORD-1007 please")
    return out, [s["body"] for s in SENT]


def model_parts(body):
    return [p for c in body["contents"] if c.get("role") == "model" for p in c["parts"]]


# ---------- 1. the request itself ----------
out, bodies = run([
    {"when": "first", "parts": [{"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
    {"when": "after_result", "parts": [{"functionCall": {"name": "check_refund_eligibility",
                                                         "args": {"order_id": "ORD-1007", "reason": "changed my mind"}}}]},
])
check("three model calls made", len(SENT) == 3, len(SENT))
check("endpoint is generateContent", all(":generateContent" in s["url"] for s in SENT))
check("api key travels in a header, not the url", SENT[0]["headers"].get("x-goog-api-key") == "test-key-not-a-real-one")
check("tools are declared on every call", all("functionDeclarations" in json.dumps(b.get("tools", [])) for b in bodies))
check("system instruction is sent", "systemInstruction" in bodies[0])
check("function results go back to the model", any("functionResponse" in json.dumps(b["contents"]) for b in bodies))
check("the amount came from the rules engine", (out["assessment"] or {}).get("amount") == 1800, out["assessment"])

# ---------- 2. a signature that is there is echoed back ----------
out, bodies = run([
    {"when": "first", "parts": [{"thoughtSignature": "SIG-abc-123",
                                 "functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
    {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
])
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
check("signature is echoed on the model part", echoed and echoed[0].get("thoughtSignature") == "SIG-abc-123", echoed)
check("signature survives to the round that follows", len(bodies) == 2 and "SIG-abc-123" in json.dumps(bodies[1]["contents"]))

# ---------- 3. no signature: nothing invented ----------
out, bodies = run([
    {"when": "first", "parts": [{"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
    {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
])
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
check("no signature is invented when the response has none",
      echoed and "thoughtSignature" not in echoed[0], echoed)
check("a turn without a signature still completes", len(bodies) == 2, len(bodies))

# ---------- 4. several calls in one response, each with its own signature ----------
out, bodies = run([
    {"when": "first", "parts": [
        {"thoughtSignature": "SIG-ONE", "functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}},
        {"thoughtSignature": "SIG-TWO", "functionCall": {"name": "check_refund_eligibility",
                                                         "args": {"order_id": "ORD-1007", "reason": "changed my mind"}}},
    ]},
    {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
])
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
sigs = [p.get("thoughtSignature") for p in echoed]
check("parallel calls keep their own signatures", sigs == ["SIG-ONE", "SIG-TWO"], sigs)
check("parallel responses go back in one turn", len([p for p in bodies[1]["contents"][-1]["parts"] if "functionResponse" in p]) == 2)

# ---------- 5. a labelled call keeps its id on the way back ----------
out, bodies = run([
    {"when": "first", "parts": [{"thoughtSignature": "SIG-X",
                                 "functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"},
                                                  "id": "call-77"}}]},
    {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
])
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
returned = [p for p in bodies[1]["contents"][-1]["parts"] if "functionResponse" in p]
check("the call id comes back on the model part", echoed and echoed[0]["functionCall"].get("id") == "call-77", echoed)
check("the call id comes back on the function response", returned and returned[0]["functionResponse"].get("id") == "call-77", returned)

# ---------- 6. the code decides when a tool must run ----------
out, bodies = run([
    {"when": "first", "parts": [{"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
    {"when": "after_result", "parts": [{"functionCall": {"name": "check_refund_eligibility",
                                                         "args": {"order_id": "ORD-1007", "reason": "changed my mind"}}}]},
])
check("a refund turn forces the lookup first",
      bodies[0].get("toolConfig", {}).get("functionCallingConfig", {}).get("allowedFunctionNames") == ["lookup_order"],
      bodies[0].get("toolConfig"))
check("then forces the eligibility check",
      bodies[1].get("toolConfig", {}).get("functionCallingConfig", {}).get("allowedFunctionNames") == ["check_refund_eligibility"],
      bodies[1].get("toolConfig"))
check("and lets it write prose after that", "toolConfig" not in bodies[2], bodies[2].get("toolConfig"))

SENT.clear(); SCRIPT.clear(); gemini._last_error = None
session = agent.Session()
agent.run_turn(session, "What is the refund window for an order in the US?")
check("a policy question is not forced", all("toolConfig" not in b["body"] for b in SENT), SENT[0]["body"].get("toolConfig"))

# ---------- 7. the numbers and citations are the engine's, not the model's ----------
out, bodies = run([
    {"when": "first", "parts": [{"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
    {"when": "after_result", "parts": [{"functionCall": {"name": "check_refund_eligibility",
                                                         "args": {"order_id": "ORD-1007", "reason": "changed my mind"}}}]},
    {"when": "after_result", "parts": [{"text": "A restocking fee of \u20b92,700 applies [REFUND-POLICY \u00a72]."}]},
])
check("a wrong figure is corrected with the engine's", "1,800" in out["reply"], out["reply"])
check("the correction says so plainly", "not the figure that applies" in out["reply"], out["reply"])
check("the addendum citation is forced in",
      any(c["label"] == "ADDENDUM-2026-03-01 \u00a72" for c in out["citations"]), out["citations"])
check("the override is recorded", any("numbers pinned" in o for o in out["overrides"]), out["overrides"])

# ---------- 8. the citation filter still holds ----------
out, bodies = run([
    {"when": "first", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73] and [MADE-UP-DOC \u00a79], refund 1800."}]},
])
check("the answer keeps a real citation", any(c["label"] == "REFUND-POLICY \u00a73" for c in out["citations"]), out["citations"])
check("an invented citation is dropped", "MADE-UP-DOC" not in out["reply"], out["reply"][-60:])

print("\n%d checks, %d failed" % (24, len(failures)))
sys.exit(1 if failures else 0)
