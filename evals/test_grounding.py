"""Unit tests for the grounding layer: one check at a time, plus two end-to-end failures.

    python evals/test_grounding.py

The first block tests each check in isolation with hand-written replies, so a failure names the
check that is broken rather than "the answer looked wrong". The last two drive a real turn through
the API with a deliberately bad reply injected where the wording comes from, and assert that the
bad reply is never shown and the turn escalates instead. That is the only way to test the layer
honestly: the real code does not produce bad replies, so the test has to plant one.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

os.environ.pop("GEMINI_API_KEY", None)
os.environ["OPSLEDGER_DB"] = os.path.join(tempfile.mkdtemp(prefix="opsledger-grounding-"), "g.db")

import grounding                      # noqa: E402

CHECKS = []
AMOUNT = {"amount": 2400, "fee": 0, "gross": 2400}
EVIDENCE = ["REGIONAL-EXCEPTIONS \u00a72", "ACCOUNT-TIER-RULES \u00a73"]


def check(name, condition, detail=""):
    CHECKS.append((name, bool(condition), detail))


def run(reply, allowed=None, assessment=None, currency="INR"):
    return grounding.verify(reply, EVIDENCE if allowed is None else allowed,
                            assessment=assessment, currency=currency)


# --------------------------------------------------------------------- each check on its own
good = "Order ORD-1019: refund of \u20b92,400 prepared. [REGIONAL-EXCEPTIONS \u00a72]"
result = run(good, assessment=AMOUNT)
check("a clean reply passes every check", result["ok"], str(result["failures"]))
check("a clean reply reports five checks", len(result["checks"]) == 5, str(len(result["checks"])))

result = run("Refund of \u20b92,400. [NO-SUCH-DOC \u00a79]", assessment=AMOUNT)
check("citation_exists: a document that does not exist fails",
      "citation_exists" in result["failures"], str(result["failures"]))
check("citation_exists: the failure names the label",
      "NO-SUCH-DOC \u00a79" in " ".join(c["detail"] for c in result["checks"]), "")

result = run("Refund of \u20b92,400. [REFUND-POLICY \u00a73]", assessment=AMOUNT)
check("citation_supported: a real section that was not in the evidence fails",
      "citation_supported" in result["failures"], str(result["failures"]))

result = run("Refund of $3.00. [REGIONAL-EXCEPTIONS \u00a72]", assessment=AMOUNT)
check("currency_matches: a dollar figure in a rupee reply fails",
      "currency_matches" in result["failures"], str(result["failures"]))

result = run("Refund of \u20b92,400, less a 30 USD fee. [REGIONAL-EXCEPTIONS \u00a72]", assessment=AMOUNT)
check("currency_matches: a written USD amount fails",
      "currency_matches" in result["failures"], str(result["failures"]))

result = run("Refund of \u20b92,400 is inside the 5000 limit. [ACCOUNT-TIER-RULES \u00a73]",
             assessment=AMOUNT)
check("amount_consistent: a figure the cited section carries passes",
      "amount_consistent" not in result["failures"], str(result["failures"]))

result = run("Refund of \u20b99,999 prepared. [REGIONAL-EXCEPTIONS \u00a72]", assessment=AMOUNT)
check("amount_consistent: a figure nothing supports fails",
      "amount_consistent" in result["failures"], str(result["failures"]))
check("amount_consistent: the failure names the figure",
      "9999" in " ".join(c["detail"] for c in result["checks"]), "")

result = run("The refund is \u20b92,400.", assessment=AMOUNT)
check("claim_supported: a figure with no citation fails",
      "claim_supported" in result["failures"], str(result["failures"]))

result = run("The return window is 10 days.", assessment=None)
check("claim_supported: a day count with no citation fails",
      "claim_supported" in result["failures"], str(result["failures"]))

result = run("I don't have a policy that covers that, and I won't guess at it.")
check("claim_supported: a reply with no figure needs no citation", result["ok"], str(result["failures"]))

result = run("")
check("an empty reply passes (nothing to verify)", result["ok"], str(result["failures"]))

result = run("A restocking fee of 15% applies. [REGIONAL-EXCEPTIONS \u00a72]", assessment=None)
check("a percentage is not a money figure", "amount_consistent" not in result["failures"],
      str(result["failures"]))

# --------------------------------------------------------------------- the layer, end to end
from fastapi.testclient import TestClient   # noqa: E402
import app as app_module                    # noqa: E402
import db                                   # noqa: E402
import interpreter_rules                    # noqa: E402

db.init_db()
client = TestClient(app_module.app)
original_describe = interpreter_rules.describe

try:
    # A reply carrying a dollar figure. The wording guard drops that sentence before grounding ever
    # sees it, so this asserts the layered behaviour rather than a grounding failure: the bad
    # sentence is gone, the turn still finishes, and the right figure is still there. Grounding
    # catches the same reply on its own, which the unit test above already shows.
    interpreter_rules.describe = lambda *a, **k: (
        "Approved: a refund of $3.00 is on its way. " + original_describe.__call__(*a, **k))
    session_id = client.get("/api/session").json()["session_id"]
    out = client.post("/api/chat", json={"session_id": session_id,
                                         "message": "Refund ORD-1019 please"}).json()
    check("end to end: a dollar sentence never reaches the reply", "$" not in out["reply"],
          out["reply"][:160])
    check("end to end: the turn still completes with the engine's figure",
          out["status"] == "awaiting_approval" and "₹2,400" in out["reply"],
          "%s / %s" % (out["status"], out["reply"][:120]))

    # A reply with an amount the engine never computed.
    interpreter_rules.describe = lambda *a, **k: (
        "Refund of \u20b99,999 prepared. [REGIONAL-EXCEPTIONS \u00a72]")
    session_id = client.get("/api/session").json()["session_id"]
    out = client.post("/api/chat", json={"session_id": session_id,
                                         "message": "Refund ORD-1021 please"}).json()
    check("end to end: an invented amount is not shown", "9,999" not in out["reply"], out["reply"][:120])
    check("end to end: that turn escalates too", out["status"] == "escalated", out["status"])
finally:
    interpreter_rules.describe = original_describe

failed = [row for row in CHECKS if not row[1]]
for name, ok, detail in CHECKS:
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, "" if ok else "  [%s]" % detail))
print("\n%d checks, %d failed" % (len(CHECKS), len(failed)))
sys.exit(1 if failed else 0)
