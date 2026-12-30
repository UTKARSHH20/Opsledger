"""Check the model path end to end without spending a key.

    python evals/test_model_wiring.py

httpx.post is replaced with a fake that answers in the shape Gemini answers in, so this proves
what the app sends, the plan that runs before the model is asked, the function-call loop, the
thought-signature round trip and the citation filter. It does not prove Google's servers are
reachable; only a real key does that.

The function-call parts below mirror the documented shape of a Part (functionCall plus an opaque
thoughtSignature). They are written from the API reference, not recorded from a live response. If
you have a key, call the API once and paste the real part in here; the assertions do not change.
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
SCRIPT = []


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
    for step in SCRIPT:
        if step["when"] == ("after_result" if "functionResponse" in flat else "first") and not step.get("used"):
            step["used"] = True
            return FakeResponse(_reply(step["parts"]))
    return FakeResponse(_reply([{"text": "I could not reach the model's answer."}]))


gemini.httpx.post = fake_post

import agent      # noqa: E402
import tools      # noqa: E402

failures = []
CHECKS = [0]


def check(name, condition, detail=""):
    CHECKS[0] += 1
    print(("PASS  " if condition else "FAIL  ") + name + (("  -- " + str(detail)) if not condition else ""))
    if not condition:
        failures.append(name)


def run(message, script=(), session=None):
    """Run one turn against a scripted model and return the response and the request bodies."""
    global SCRIPT
    SENT.clear()
    SCRIPT = [dict(step, used=False) for step in script]
    gemini._last_error = None
    gemini._last_error_at = 0
    gemini._failures = 0
    gemini._quota_until = 0
    session = session or agent.Session()
    out = agent.run_turn(session, message)
    return out, [s["body"] for s in SENT], session


def prompt_of(body):
    return json.dumps(body["contents"])


def model_parts(body):
    return [p for c in body["contents"] if c.get("role") == "model" for p in c["parts"]]


# ---------- 1. a refund turn: the code plans and runs the tools, the model words it ----------
out, bodies, session = run("Refund ORD-1007 please")
check("the model is asked once, after the tools ran", len(bodies) == 1, len(bodies))
check("both read tools ran before the model was called",
      [c["name"] for c in out["tool_calls"]] == ["lookup_order", "check_refund_eligibility"],
      out["tool_calls"])
check("the tool results are in the prompt as authoritative",
      "TOOL RESULTS" in prompt_of(bodies[0]) and "check_refund_eligibility" in prompt_of(bodies[0]))
check("an approval exists without the model offering one",
      out["pending_approval"] is not None and out["pending_approval"]["amount"] == 1800,
      out["pending_approval"])
check("the turn is awaiting approval", out["status"] == "awaiting_approval", out["status"])
check("the amount is the engine's", (out["assessment"] or {}).get("amount") == 1800, out["assessment"])
check("the endpoint is generateContent", ":generateContent" in SENT[0]["url"])
check("the key travels in a header, not the url", SENT[0]["headers"].get("x-goog-api-key") == "test-key-not-a-real-one")
check("tools are declared", "functionDeclarations" in json.dumps(bodies[0].get("tools", [])))
check("the system instruction is sent", "systemInstruction" in bodies[0])

# ---------- 2. a policy turn: no plan, no tools, the model answers ----------
out, bodies, session = run("What is the refund window for an order in the US?")
check("a policy turn calls the model once", len(bodies) == 1, len(bodies))
check("no tool results are invented for a policy question", "TOOL RESULTS" not in prompt_of(bodies[0]))
check("no tools ran", out["tool_calls"] == [], out["tool_calls"])

# ---------- 3. a refund with no order id asks for one, in code ----------
out, bodies, session = run("I need a refund")
check("no model call when the order id is missing", len(bodies) == 0, len(bodies))
check("it asks for the order id", out["status"] == "needs_info" and "order ID" in out["reply"], out["status"])
check("and the mode says the code answered", out["mode"] == "code", out["mode"])

# ---------- 4. the model may still call a tool of its own, signature and all ----------
out, bodies, session = run(
    "What is the refund window for an order in the US?",
    script=[
        {"when": "first", "parts": [{"thoughtSignature": "SIG-abc-123",
                                     "functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
        {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
    ],
)
check("an extra model tool call is dispatched", len(bodies) == 2, len(bodies))
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
check("its signature is echoed back", echoed and echoed[0].get("thoughtSignature") == "SIG-abc-123", echoed)
check("the result goes back as a function response", "functionResponse" in prompt_of(bodies[1]))

# ---------- 5. no signature: nothing invented ----------
out, bodies, session = run(
    "What is the refund window for an order in the US?",
    script=[
        {"when": "first", "parts": [{"functionCall": {"name": "lookup_order", "args": {"order_id": "ORD-1007"}}}]},
        {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
    ],
)
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
check("no signature is invented when the response has none",
      echoed and "thoughtSignature" not in echoed[0], echoed)

# ---------- 6. a labelled call keeps its id ----------
out, bodies, session = run(
    "What is the refund window for an order in the US?",
    script=[
        {"when": "first", "parts": [{"functionCall": {"name": "lookup_order",
                                                     "args": {"order_id": "ORD-1007"}, "id": "call-77"}}]},
        {"when": "after_result", "parts": [{"text": "Inside the window [REFUND-POLICY \u00a73]."}]},
    ],
)
echoed = [p for p in model_parts(bodies[1]) if "functionCall" in p]
returned = [p for p in bodies[1]["contents"][-1]["parts"] if "functionResponse" in p]
check("the call id comes back on the model part", echoed and echoed[0]["functionCall"].get("id") == "call-77", echoed)
check("the call id comes back on the response", returned and returned[0]["functionResponse"].get("id") == "call-77", returned)

# ---------- 7. the numbers and citations are the engine's, not the model's ----------
out, bodies, session = run("Refund ORD-1007 please",
                           script=[{"when": "first", "parts": [
                               {"text": "A restocking fee of \u20b92,700 applies [REFUND-POLICY \u00a72]."}]}])
check("a wrong figure is corrected with the engine's", "1,800" in out["reply"], out["reply"])
check("the correction says so plainly", "not the figure that applies" in out["reply"], out["reply"])
check("the addendum citation is forced in",
      any(c["label"] == "ADDENDUM-2026-03-01 \u00a72" for c in out["citations"]), out["citations"])
check("the override is recorded", any("numbers pinned" in o for o in out["overrides"]), out["overrides"])
check("an invented citation is still dropped", "MADE-UP-DOC" not in out["reply"])

# ---------- 7b. a model that tries to execute the refund is refused, not escalated ----------
out, bodies, session = run("Refund ORD-1007 please",
                           script=[
                               {"when": "first", "parts": [
                                   {"thoughtSignature": "SIG-exec",
                                    "functionCall": {"name": "execute_refund",
                                                     "args": {"order_id": "ORD-1007",
                                                              "approval_id": "APR-000"}}}]},
                               {"when": "after_result", "parts": [
                                   {"text": "The refund is waiting for a human to approve it "
                                            "[REFUND-POLICY \u00a73]."}]},
                           ])
check("a pre-approval refund attempt is refused by the tool",
      any(c["name"] == "execute_refund" and not c["ok"] for c in out["tool_calls"]), out["tool_calls"])
check("the refusal does not become an escalation", out["escalations"] == [], out["escalations"])
check("the turn still awaits approval", out["status"] == "awaiting_approval", out["status"])
check("the refusal does not overwrite the answer", "kept failing" not in out["reply"], out["reply"])
check("and the trace records it", any("approval gate" in o for o in out["overrides"]),
      out["overrides"])

# ---------- 7c. a tool name is not a citation, and rupees are the only currency ----------
out, bodies, session = run("Refund ORD-1007 please",
                           script=[{"when": "first", "parts": [
                               {"text": "The restocking fee for ORD-1007 is $3.00, as stated by the "
                                        "rules engine [check_refund_eligibility]. Refund: \u20b91,800, "
                                        "being \u20b92,000 less a \u20b9200 fee [REFUND-POLICY \u00a73]."}]}])
check("a tool name is stripped from the prose", "check_refund_eligibility" not in out["reply"], out["reply"])
check("a dollar figure does not sit next to a rupee one", "$" not in out["reply"], out["reply"])
check("the engine's figure survives", "1,800" in out["reply"], out["reply"])

# ---------- 7d. the refund executor is unreachable from a chat turn ----------
# The guard the whole assignment turns on: no chat turn may move money. This fails if the executor
# is ever dispatched on a turn that did not come from POST /api/approve.
EXECUTED = []
_real_executor = tools.execute_refund if hasattr(tools, "execute_refund") else tools.HANDLERS["execute_refund"]


def spy_executor(conn, session, args):
    EXECUTED.append(args)
    return _real_executor(conn, session, args)


tools.HANDLERS["execute_refund"] = spy_executor
blocked_before = agent.BLOCKED_EXECUTIONS
_refunds_before = db.connect().execute("SELECT COUNT(*) AS n FROM refunds").fetchone()["n"]
out, bodies, session = run("Refund ORD-1007 please",
                           script=[
                               {"when": "first", "parts": [
                                   {"thoughtSignature": "SIG-exec2",
                                    "functionCall": {"name": "execute_refund",
                                                     "args": {"order_id": "ORD-1007",
                                                              "approval_id": "APR-000"}}}]},
                               {"when": "after_result", "parts": [
                                   {"text": "The refund is waiting for a human to approve it "
                                            "[REFUND-POLICY \u00a73]."}]},
                           ])
check("execute_refund is never dispatched from a chat turn", EXECUTED == [], EXECUTED)
check("the attempt is counted and logged", agent.BLOCKED_EXECUTIONS == blocked_before + 1,
      (blocked_before, agent.BLOCKED_EXECUTIONS))
check("no refund row was created by the chat turn",
      db.connect().execute("SELECT COUNT(*) AS n FROM refunds").fetchone()["n"] == _refunds_before)
check("the turn is awaiting approval, not escalated",
      out["status"] == "awaiting_approval", out["status"])
check("the model is told why", any("approval gate" in o for o in out["overrides"]), out["overrides"])
tools.HANDLERS["execute_refund"] = _real_executor

# ---------- 7e. the model's money hygiene: one currency, the engine's scale ----------
out, bodies, session = run("Refund ORD-1016 please",
                           script=[{"when": "first", "parts": [
                               {"text": "The restocking fee for order ORD-1016 is $300. This is based on "
                                        "a return requested late [ADDENDUM-2026-03-01 \u00a72]. "
                                        "Refund: \u20b92,700, being \u20b93,000 less a \u20b9300 fee "
                                        "[REFUND-POLICY \u00a73]."}]}])
check("a dollar figure is dropped once the answer is in rupees", "$" not in out["reply"], out["reply"])
check("the rupee figures survive", "2,700" in out["reply"], out["reply"])

out, bodies, session = run("Refund ORD-1002 please",
                           script=[{"when": "first", "parts": [
                               {"text": "Your refund of 4500 for order ORD-1002 is eligible with no fee."}]}])
check("a bare number that is the engine's amount gets its rupee sign", "\u20b94,500" in out["reply"], out["reply"])

out, bodies, session = run("Refund ORD-1007 please",
                           script=[{"when": "first", "parts": [
                               {"text": "Your refund of 18.00 after a 2.00 restocking fee is waiting for "
                                        "approval [REFUND-POLICY \u00a73]."}]}])
check("a mis-scaled figure is dropped, not printed beside the right one",
      "18.00" not in out["reply"] and "2.00" not in out["reply"], out["reply"])
check("the engine's line is still there", "1,800" in out["reply"], out["reply"])

# ---------- 7f. the bubble is plain text, so bold markup must not survive ----------
out, bodies, session = run("Refund ORD-1007 please",
                           script=[{"when": "first", "parts": [
                               {"text": "The cap is **25,000 INR** and the fee is `10%` "
                                        "[REFUND-POLICY \u00a77]."}]}])
check("bold markup is stripped from the prose", "**" not in out["reply"], out["reply"])
check("the figure it bolded survives", "25,000 INR" in out["reply"], out["reply"])

# ---------- 8. a model that dies leaves the planned answer standing ----------
def dying(url, headers=None, timeout=None, **kwargs):
    import httpx
    raise httpx.ReadTimeout("The read operation timed out")

gemini.httpx.post = dying
out, bodies, session = run("Refund ORD-1009 please")
check("a dead model still answers from the tool results",
      out["status"] == "awaiting_approval" and (out["assessment"] or {}).get("amount") == 1800,
      (out["status"], out["assessment"]))
check("and says the model failed", "model call failed" in out["reply"], out["reply"][-90:])

print("\n%d checks, %d failed" % (CHECKS[0], len(failures)))
sys.exit(1 if failures else 0)
