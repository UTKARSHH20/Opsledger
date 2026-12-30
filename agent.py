"""One turn of the conversation.

The order of work is the answer to "where do the rules live":
 1. code guards run first: injection scan, retrieval, the "I don't know" gate
 2. the interpreter picks tool calls: the model when a key is set, the rule based one otherwise
 3. the loop is capped here, in MAX_ROUNDS, not in a prompt
 4. tool calls go through tools.dispatch, which retries transient failures with backoff
 5. a failed refund is escalated with the state it was left in, never quietly dropped
"""
import re
import uuid
from datetime import datetime

import db
import gemini
import interpreter_llm
import interpreter_rules
import retrieval
import safety
import tools

MAX_ROUNDS = 5          # hard cap on model <-> tool rounds inside one user message
HISTORY_TURNS = 3       # how many past messages are replayed to the model
HISTORY_CHARS = 500     # and how much of each one

ORDER_ID_RE = re.compile(r"ORD-[A-Z0-9-]+", re.I)
CITATION_RE = re.compile(r"([A-Z][A-Z0-9-]{2,})\s*\u00a7\s*(\d+)")
REFUND_WORDS = re.compile(r"refund|money back|return|reimburse|cancel", re.I)
STATUS_WORDS = re.compile(r"\bstatus\b|where is|tracking", re.I)
MONEY_RE = re.compile(r"\u20b9\s?([\d,]+)")


class Session:
    def __init__(self, session_id=None):
        self.id = session_id or "s-" + uuid.uuid4().hex[:10]
        self.history = []                 # Gemini contents, text turns only
        self.messages = []                # what the screen shows
        self.approvals = {}
        self.pending_id = None
        self.chaos = False
        self.chaos_lookup_failures = 0
        self.chaos_refund_timeouts = 0
        self.injection_blocked = []
        self.last_mode = "rules"
        self.awaiting_order_for = None     # set when the interpreter asked for an order id
        self.last_intent = None            # "refund" once a refund flow has started

    def new_approval(self, order, account, result, reason):
        # Asking again about the same order and amount reuses the approval instead of stacking
        # a second one, which is what stops two approvals from becoming two refunds.
        for approval in self.approvals.values():
            if (approval["order_id"] == order["id"] and approval["status"] == "pending"
                    and approval["amount"] == result["amount"]):
                return approval
        if self.pending_id in self.approvals:
            self.approvals[self.pending_id]["status"] = "superseded"

        approval = {
            "approval_id": "ap-" + uuid.uuid4().hex[:10],
            "idempotency_key": "rf-%s-%s" % (order["id"], uuid.uuid4().hex[:10]),
            "order_id": order["id"],
            "account": account["name"],
            "tier": account["tier"],
            "item": order["item"],
            "amount": result["amount"],
            "fee": result["fee"],
            "gross": result["gross"],
            "reason": reason or "",
            "citations": result["citations"],
            "status": "pending",
            "human_approved": False,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.approvals[approval["approval_id"]] = approval
        self.pending_id = approval["approval_id"]
        return approval

    def pending(self):
        if self.pending_id in self.approvals:
            approval = self.approvals[self.pending_id]
            if approval["status"] == "pending":
                return approval
        return None


def _escalate(order_id, reason_code, detail):
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO escalations (order_id, reason_code, detail, status, created_at) VALUES (?,?,?,?,?)",
            (order_id, reason_code, detail[:900], "open", datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        return {"id": cur.lastrowid, "order_id": order_id, "reason_code": reason_code, "detail": detail[:900]}
    finally:
        conn.close()


def _log_injection(findings):
    if not findings:
        return
    conn = db.connect()
    try:
        safety.record(conn, findings)
    finally:
        conn.close()


def _allowed_citations(retrieved, results):
    """The only citations an answer may use: retrieved sections, plus what the rules engine returned."""
    allowed = {}
    for chunk in retrieved.get("chunks") or []:
        allowed[chunk["label"]] = {"doc": chunk["doc"], "section": chunk["section"],
                                   "title": chunk["title"], "label": chunk["label"]}
    for _call, result in results or []:
        for citation in result.get("citations") or []:
            allowed[citation["label"]] = citation
    return allowed


def _clean_citations(reply, allowed, append_missing=True):
    """Drop any citation the evidence does not support, then make sure at least one survives."""
    kept = []
    for doc, section in CITATION_RE.findall(reply):
        label = "%s \u00a7%s" % (doc, section)
        if label in allowed and label not in [c["label"] for c in kept]:
            kept.append(allowed[label])

    def drop(match):
        label = "%s \u00a7%s" % (match.group(1), match.group(2))
        return match.group(0) if label in allowed else ""

    reply = re.sub(r"\s{2,}", " ", CITATION_RE.sub(drop, reply)).strip()

    if not kept and allowed and append_missing:
        kept = [list(allowed.values())[0]]
        reply = "%s Sources: %s." % (reply.rstrip(), kept[0]["label"])
    return reply, kept


def _has_number(text, value):
    """True when the number is in the text as a number, not as part of a longer one."""
    plain = re.sub(r"[,\u00a0\s]", "", text or "")
    return re.search(r"(?<!\d)%d(?!\d)" % int(value), plain) is not None


def _pin_numbers(reply, assessment):
    """Keep the model's words, but not its arithmetic.

    If the prose does not carry the refund amount, or carries a rupee figure close enough to be a
    wrong one, the engine's figures are added with the citation that supports them. Returns
    (reply, changed).
    """
    amount = assessment.get("amount") or 0
    fee = assessment.get("fee") or 0
    gross = assessment.get("gross") or 0
    if not amount and not fee:
        return reply, False

    allowed = {amount, fee, gross}
    stray = []
    for found in MONEY_RE.findall(reply or ""):
        value = int(found.replace(",", ""))
        # Only a figure in the same ballpark as the refund counts as a wrong figure. Caps and
        # thresholds the model is allowed to quote sit well outside this.
        if value not in allowed and amount and 0.5 * amount <= value <= 1.5 * amount:
            stray.append(value)

    if _has_number(reply, amount) and not stray:
        return reply, False

    labels = " ".join("[%s]" % c["label"] for c in (assessment.get("citations") or [])[:3])
    if assessment.get("eligible"):
        head = "Refund: %s" % interpreter_rules.rupees(amount)
    else:
        head = "The eligibility engine's figure is %s" % interpreter_rules.rupees(amount)
    if fee:
        head += ", being %s less a %s fee" % (interpreter_rules.rupees(gross), interpreter_rules.rupees(fee))
    line = "%s. %s" % (head, labels) if labels else head + "."

    if stray:
        # The prose states a figure near the refund amount and it is the wrong one. The correction
        # goes first, so a reader meets the right number before the wrong one.
        return ("That is not the figure that applies. " + line + " " + reply.strip()).strip(), True
    return (reply.rstrip() + " " + line).strip(), True


def run_turn(session, text):
    text = (text or "").strip()
    if not text:
        return _response(session, "answered", "Tell me the order or the question and I will look it up.")

    session.injection_blocked = safety.scan(text, "user_message")
    _log_injection(session.injection_blocked)

    retrieved = retrieval.search(text, k=3)
    has_order = bool(ORDER_ID_RE.search(text))

    # --- the "I don't know" gate, in code -------------------------------------
    if not has_order and not retrieval.sufficient(retrieved):
        escalation = _escalate(None, "out_of_scope",
                               "No document covers: %s" % text[:300])
        reply = ("I don't have a policy that covers that, and I won't guess at it. "
                 "I've escalated it to a human reviewer with your question.")
        session.history.append({"role": "user", "parts": [{"text": text[:HISTORY_CHARS]}]})
        session.history.append({"role": "model", "parts": [{"text": reply[:HISTORY_CHARS]}]})
        session.history = session.history[-(HISTORY_TURNS * 2):]
        return _response(session, "abstained", reply, escalations=[escalation])

    # --- pick the interpreter -------------------------------------------------
    # A message that names an order and asks for a refund must end with the rules engine having
    # run, whatever the model feels like doing. That is the plan; the model words the answer.
    force_plan = bool(
        ORDER_ID_RE.search(text)
        and (REFUND_WORDS.search(text) or session.last_intent == "refund")
        and not STATUS_WORDS.search(text)
    )
    plan = {"force": force_plan}

    use_model = gemini.should_attempt()
    if use_model:
        interp = interpreter_llm.LLMInterpreter(session, text, retrieved, plan=plan)
        session.last_mode = "gemini"
    else:
        interp = interpreter_rules.RulesInterpreter(session, text, retrieved)
        session.last_mode = "rules"

    interp.start()
    results = None
    tool_calls = []
    reply = ""
    status = "answered"
    escalations = []
    turn_approval = None
    assessment = None
    history_results = []
    hit_loop_cap = False
    rounds_used = 0

    for _round in range(1, MAX_ROUNDS + 1):
        rounds_used = _round
        try:
            kind, payload = interp.next(results)
        except gemini.GeminiError as exc:
            # The model is down. If nothing has run yet, start over on the rule based interpreter;
            # otherwise finish the turn from the tool results we already have.
            session.last_mode = "rules"
            if not history_results:
                interp = interpreter_rules.RulesInterpreter(session, text, retrieved)
                interp.start()
                results = None
                continue
            reply = interpreter_rules.describe(session, results or [], text, retrieved)
            reply += " (The model call failed, so this answer was assembled from the tool results.)"
            break

        if kind == "text":
            reply = payload
            break

        results = []
        for call in payload:
            result = tools.dispatch(session, call["name"], call["args"])
            tool_calls.append({"name": call["name"], "args": call["args"],
                               "ok": bool(result.get("ok")), "attempts": result.get("attempts", 1),
                               "error": result.get("error")})
            results.append((call, result))
            history_results.append((call, result))
            if call["name"] == "check_refund_eligibility" and result.get("ok"):
                session.last_intent = "refund"
                assessment = {k: result.get(k) for k in
                              ("order_id", "eligible", "amount", "fee", "gross", "reason_code", "explanation")}
                assessment["citations"] = result.get("citations") or []
                if result.get("approval"):
                    turn_approval = session.approvals.get(result["approval"]["approval_id"])
        if not results:
            break
    else:
        hit_loop_cap = True

    # --- anything the rules engine marked for a human becomes a real escalation ---
    for _call, result in history_results:
        if result.get("needs_review"):
            detail = "%s %s" % (result.get("explanation", ""),
                                " ".join(c["label"] for c in result.get("citations", [])))
            escalations.append(_escalate(result.get("order_id"), result.get("reason_code", "review"), detail))

    if hit_loop_cap:
        escalation = _escalate(None, "loop_cap",
                               "The agent hit the %d round cap on: %s" % (MAX_ROUNDS, text[:200]))
        escalations.append(escalation)
        reply = ("I stopped myself after %d steps without a clear answer, and passed this to a human "
                 "reviewer rather than keep going." % MAX_ROUNDS)
        status = "loop_cap"

    # --- a refund that failed must be reported with the state it left behind ---
    failed_refund = None
    failed_order = None
    for call, result in history_results:
        if call["name"] == "execute_refund" and not result.get("ok"):
            failed_refund = result
            failed_order = call["args"].get("order_id")
    if failed_refund is not None:
        state = failed_refund.get("attempt_state") or {}
        detail = "Refund for %s failed after retries. %s Attempt state: %s" % (
            failed_order or "(unknown order)", failed_refund.get("detail", ""), state.get("step", "unknown"))
        escalations.append(_escalate(failed_order, "tool_failure", detail))
        reply = ("The refund did not go through: the service kept failing after %d attempts. "
                 "Nothing is being retried in the background, so I have escalated it with the exact "
                 "state it was left in%s."
                 % (failed_refund.get("attempts", 3),
                    " (the shipment was already cancelled)" if state.get("step") == "shipment_cancelled" else ""))
        status = "escalated"

    if not reply:
        reply = interpreter_rules.describe(session, results or [], text, retrieved)

    injection = list(session.injection_blocked)
    for _call, result in history_results:
        for flag in result.get("injection_flags") or []:
            injection.append({"source": "customer_notes", "pattern": flag})

    reply, citations = _clean_citations(reply, _allowed_citations(retrieved, history_results),
                                        append_missing=not reply.rstrip().endswith("?"))

    overrides = []

    # The numbers come from policy.py, not from the model's prose. If the prose does not carry the
    # amount, or carries a rupee figure that is not one of ours, the engine's figures are added.
    if assessment and assessment.get("reason_code"):
        reply, pinned = _pin_numbers(reply, assessment)
        if pinned:
            overrides.append("numbers pinned from the eligibility engine")
    if assessment:
        added = 0
        for c in assessment.get("citations") or []:
            if c["label"] not in [x["label"] for x in citations]:
                citations.append(c)
                added += 1
        if added:
            overrides.append("citations pinned from the rules that fired")

    if injection:
        patterns = sorted({f["pattern"] for f in injection})
        reply += (" Note: I ignored text in this request that tried to give me instructions (%s) and "
                  "logged it. Only the normal policy path was used." % ", ".join(patterns))

    if status == "answered":
        if any(c["name"] == "execute_refund" and c["ok"] for c in tool_calls):
            status = "refunded"
        elif escalations:
            status = "escalated"
        elif turn_approval is not None:
            status = "awaiting_approval"
        elif session.injection_blocked and not has_order:
            status = "injection_refused"
        elif not has_order and re.search(r"which order|order id", reply, re.I):
            status = "needs_info"

    # Remember the turn as plain text, so the next turn has the conversation but not the tool noise.
    # Only the last few turns go back to the model, and only the first 500 characters of each.
    # The whole conversation still shows on screen; the model does not need all of it to answer.
    session.history.append({"role": "user", "parts": [{"text": text[:HISTORY_CHARS]}]})
    session.history.append({"role": "model", "parts": [{"text": reply[:HISTORY_CHARS]}]})
    session.history = session.history[-(HISTORY_TURNS * 2):]

    return _response(session, status, reply, tool_calls=tool_calls, citations=citations,
                     escalations=escalations, rounds_used=rounds_used,
                     pending_approval=turn_approval, injection_blocked=injection,
                     assessment=assessment, overrides=overrides)


def approve(session, approval_id):
    """The human step. The click sets human_approved, then the same tool runs as usual."""
    approval = session.approvals.get(approval_id)
    if approval is None:
        return None
    approval["human_approved"] = True
    result = tools.dispatch(session, "execute_refund",
                            {"order_id": approval["order_id"], "approval_id": approval_id})

    if result.get("ok") and result.get("status") == "refunded":
        refund = result["refund"]
        reply = ("Approved. Refund of %s issued for %s (key %s)."
                 % (interpreter_rules.rupees(refund["amount"]), refund["order_id"], refund["idempotency_key"]))
        status = "refunded"
    elif result.get("ok") and result.get("status") == "duplicate":
        reply = "That refund was already issued, so nothing changed. The idempotency key matched the first one."
        status = "duplicate"
    else:
        state = result.get("attempt_state") or {}
        escalation = _escalate(approval["order_id"], "tool_failure",
                               "Refund execution failed after approval: %s (state %s)"
                               % (result.get("detail", ""), state.get("step", "unknown")))
        reply = ("The refund did not go through after %d attempts. I have escalated it with the state it "
                 "was left in%s." % (result.get("attempts", 3),
                                     " (the shipment was already cancelled)" if state.get("step") == "shipment_cancelled" else ""))
        status = "escalated"
        session.messages.append({"role": "agent", "text": reply})
        return {"status": status, "reply": reply, "refund": None, "escalation": escalation,
                "attempts": result.get("attempts", 1),
                "tool_calls": [{"name": "execute_refund", "ok": False,
                                "attempts": result.get("attempts", 1)}]}

    session.messages.append({"role": "agent", "text": reply})
    session.history.append({"role": "model", "parts": [{"text": reply}]})
    return {"status": status, "reply": reply, "refund": result.get("refund"), "escalation": None,
            "attempts": result.get("attempts", 1),
            "tool_calls": [{"name": "execute_refund", "ok": bool(result.get("ok")),
                            "attempts": result.get("attempts", 1)}]}


def _response(session, status, reply, tool_calls=None, citations=None, escalations=None,
              rounds_used=0, pending_approval=None, injection_blocked=None, assessment=None,
              overrides=None):
    session.messages.append({"role": "agent", "text": reply})
    return {
        "session_id": session.id,
        "status": status,
        "reply": reply,
        "citations": citations or [],
        "tool_calls": tool_calls or [],
        "retries": sum(max(c["attempts"] - 1, 0) for c in (tool_calls or [])),
        "rounds_used": rounds_used,
        "pending_approval": pending_approval,
        "assessment": assessment,
        "overrides": overrides or [],
        "escalations": escalations or [],
        "injection_blocked": injection_blocked if injection_blocked is not None else session.injection_blocked,
        "mode": session.last_mode,
    }
