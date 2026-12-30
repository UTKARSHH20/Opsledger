"""One turn of the conversation.

The shape is deliberate, and it is the answer to "where does the decision live":

 1. code guards first: the injection scan, retrieval, and the "I don't know" gate
 2. the PLAN, decided here from the message and the conversation, before the model is asked
    anything. An order id means look it up and run the refund rules. A refund with no order id
    means ask for the id. Anything else is a policy question.
 3. the tools the rules need are run by the planner, in code. An allowed refund becomes a pending
    approval there, not because a model decided to offer one.
 4. only then is the model asked, and only to word the answer from those results. It may still
    call extra tools if it wants to.
 5. the numbers and the citations in the answer come from the rules engine, not from the prose.
 6. the loop is capped here, in MAX_ROUNDS, and a failed refund is escalated with the state it
    was left in.
"""
import json
import re
import time
import uuid
from datetime import datetime

import db
import gemini
import grounding
import interpreter_llm
import interpreter_rules
import request_trace
import retrieval
import safety
import tools

BLOCKED_EXECUTIONS = 0     # refund executions refused because they came from a chat turn
MAX_ROUNDS = 5          # hard cap on model <-> tool rounds inside one user message
HISTORY_TURNS = 3       # how many past messages are replayed to the model
HISTORY_CHARS = 500     # and how much of each one

ORDER_ID_RE = re.compile(r"ORD-[A-Z0-9-]+", re.I)
CITATION_RE = re.compile(r"([A-Z][A-Z0-9-]{2,})\s*\u00a7\s*(\d+)")
REFUND_WORDS = re.compile(r"refund|money back|return|reimburse|cancel|restock|\bfee\b|eligib", re.I)
STATUS_WORDS = re.compile(r"\bstatus\b|where is|tracking", re.I)
MONEY_RE = re.compile(r"\u20b9\s?([\d,]+)")

PLAN_REFUND = "refund"
PLAN_STATUS = "status"
PLAN_NEEDS_ORDER = "needs_order"
PLAN_POLICY = "policy"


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
        self.awaiting_order_for = None     # set when the turn asked for an order id
        self.last_intent = None            # "refund" once a refund flow has started
        self.last_order_id = None          # so "refund it" on the next line knows the order
        self.tool_ms = []                  # how long each tool call took, for the trace and metrics

    def new_approval(self, order, account, result, reason):
        # Asking again about the same order and amount reuses the approval instead of stacking a
        # second one, which is what stops two approvals from becoming two refunds.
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


# --------------------------------------------------------------------------- the plan
def plan_turn(session, text):
    """What this turn has to do, decided from the words and the conversation, not by the model."""
    found = ORDER_ID_RE.findall(text.upper())
    order_id = found[0] if found else None
    wants_refund = bool(REFUND_WORDS.search(text)) or session.last_intent == "refund"
    wants_status = bool(STATUS_WORDS.search(text))
    policy_question = bool(interpreter_rules.POLICY_Q.search(text))

    # "refund it" or "and the fee?" on a later line, with no id, is still about the last order.
    if (order_id is None and wants_refund and not policy_question
            and session.last_order_id and len(text.split()) <= 8):
        order_id = session.last_order_id

    if order_id:
        kind = PLAN_STATUS if (wants_status and not wants_refund) else PLAN_REFUND
        return {"kind": kind, "order_id": order_id}
    if wants_refund and not policy_question:
        return {"kind": PLAN_NEEDS_ORDER, "order_id": None}
    return {"kind": PLAN_POLICY, "order_id": None}


def run_plan(session, plan, text):
    """Run the tools the rules need, in code, before the model is asked to word anything."""
    results = []
    if plan["kind"] not in (PLAN_REFUND, PLAN_STATUS):
        return results

    order_id = plan["order_id"]
    call = {"name": "lookup_order", "args": {"order_id": order_id}}
    results.append((call, _dispatch(session, call)))
    session.last_order_id = order_id

    if plan["kind"] == PLAN_REFUND and results[-1][1].get("ok"):
        call = {"name": "check_refund_eligibility", "args": {"order_id": order_id, "reason": text}}
        results.append((call, _dispatch(session, call)))
        session.last_intent = "refund"
    return results


def _dispatch(session, call):
    """tools.dispatch, with the time it took recorded on the session.

    The timing is the only thing this adds: the result is returned untouched, so the tools and
    everything downstream of them behave exactly as they did.
    """
    started = time.perf_counter()
    result = tools.dispatch(session, call["name"], call["args"])
    session.tool_ms.append((time.perf_counter() - started) * 1000.0)
    return result


def _assessment_of(result):
    if not result or not result.get("ok") or "reason_code" not in result:
        return None
    assessment = {k: result.get(k) for k in
                  ("order_id", "eligible", "amount", "fee", "gross", "reason_code", "explanation")}
    assessment["citations"] = result.get("citations") or []
    return assessment


def _approval_of(result, session):
    if result and result.get("approval"):
        return session.approvals.get(result["approval"]["approval_id"])
    return None


def _tool_log(results):
    return [{"name": call["name"], "args": call["args"], "ok": bool(result.get("ok")),
             "attempts": result.get("attempts", 1), "error": result.get("error")}
            for call, result in results]


# --------------------------------------------------------------------------- the wording
def _dispatch_from_model(session, call):
    """A chat turn may read and assess. It may not move money.

    The refund executor is reachable from exactly one place: POST /api/approve, after a human has
    clicked. If a model asks for it here, the call is not dispatched at all, the attempt is logged
    loudly and the model is told why, so it words the approval instead of a refund.
    """
    global BLOCKED_EXECUTIONS
    if call["name"] == "execute_refund":
        BLOCKED_EXECUTIONS += 1
        print("BLOCKED execute_refund on a chat turn (order %s): the approval gate is the only "
              "route to a refund" % (call.get("args") or {}).get("order_id"), flush=True)
        return {"ok": False, "blocked": True, "error": "approval_required",
                "detail": "A refund is executed only when a human approves it. This turn offers the "
                          "approval; it does not spend it."}
    return _dispatch(session, call)


def _word_with_model(session, text, retrieved, planned):
    """Ask the model to word the answer. Returns (reply, results, tool_calls, hit_loop_cap)."""
    interp = interpreter_llm.LLMInterpreter(session, text, retrieved, planned=planned)
    interp.start()

    results = None
    tool_calls = []
    history = list(planned)
    for round_no in range(1, MAX_ROUNDS + 1):
        try:
            kind, payload = interp.next(results)
        except gemini.GeminiError:
            session.last_mode = "rules"
            reply = interpreter_rules.describe(session, history, text, retrieved)
            return reply + " (The model call failed, so this answer was assembled from the tool results.)", \
                history, tool_calls, False

        if kind == "text":
            return payload, history, tool_calls, False

        results = []
        for call in payload:
            result = _dispatch_from_model(session, call)
            tool_calls.append({"name": call["name"], "args": call["args"], "ok": bool(result.get("ok")),
                               "attempts": result.get("attempts", 1), "error": result.get("error")})
            results.append((call, result))
            history.append((call, result))
        if not results:
            return "", history, tool_calls, False

    return "", history, tool_calls, True


def _has_number(text, value):
    """True when the number is in the text as a number, not as part of a longer one."""
    plain = re.sub(r"[,\u00a0\s]", "", text or "")
    return re.search(r"(?<!\d)%d(?!\d)" % int(value), plain) is not None


def _pin_numbers(reply, assessment):
    """Keep the model's words, but not its arithmetic.

    If the answer does not carry the refund amount, or carries a rupee figure near enough to be a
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
        # goes first, and the sentence that carried the wrong figure goes: a reader should not be
        # left holding a false amount with a correction in front of it.
        kept = [sentence for sentence in re.split(r"(?<=[.!?])\s+", reply)
                if not any(int(found.replace(",", "")) in stray
                           for found in MONEY_RE.findall(sentence))]
        body = " ".join(kept).strip()
        return ("That is not the figure that applies. " + line + (" " + body if body else "")).strip(), True
    return (reply.rstrip() + " " + line).strip(), True


TOOL_TAG_RE = re.compile(r"\s*\[(?:lookup_order|check_refund_eligibility|execute_refund|search_policy|"
                         r"get_policy_document|escalate_to_human|escalate)\]")
FOREIGN_MONEY_RE = re.compile(r"\$\s?\d|\bUSD\b|\bdollars?\b", re.IGNORECASE)
BARE_MONEY_RE = re.compile(r"(?<![\d.,\u20b9\u00a7-])(\d{1,3}(?:,\d{3})+|\d+)(?!\d)"
                           r"(?!\s*(?:day|days|hour|hours|week|weeks|month|months|%|\u00a7))")
SCALED_MONEY_RE = re.compile(r"(?<![\d.,])(\d+\.\d{2})(?![\d])")


MARKDOWN_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__|`([^`]+)`", re.DOTALL)


def _strip_markdown(reply):
    """The chat bubble is plain text, so asterisks around a figure reach the customer as asterisks.
    The model likes to bold a number; the answer is the number, without the markup."""
    def plain(match):
        return next(group for group in match.groups() if group is not None)
    return MARKDOWN_RE.sub(plain, reply or "")


def _strip_tool_tags(reply):
    """The prompt labels each tool result with the tool's name, and the model sometimes copies that
    label into the answer as if it were a citation. Only a document section is a citation."""
    return re.sub(r"\s{2,}", " ", TOOL_TAG_RE.sub("", reply or "")).strip()


def _drop_foreign_money(reply, force=False):
    """Every price in this catalogue is in rupees, so a dollar figure in the prose is a model
    artefact and always the wrong number. Drop the sentence that carries it rather than print a
    second, contradicting price next to the engine's figure."""
    if not reply:
        return reply
    if not force and "\u20b9" not in reply:
        return reply
    sentences = re.split(r"(?<=[.!?])\s+", reply)
    kept = [sentence for sentence in sentences if not FOREIGN_MONEY_RE.search(sentence)]
    return " ".join(kept).strip() if len(kept) != len(sentences) else reply


def _drop_scaled_money(reply, assessment):
    """A model that has seen 1800 sometimes writes "18.00". Every price here is whole rupees, so a
    two-decimal figure that is a hundredth of an engine number is that number mis-scaled: drop the
    sentence rather than print it beside the right one."""
    values = {int(v) for v in (assessment.get("amount"), assessment.get("fee"), assessment.get("gross")) if v}
    if not reply or not values:
        return reply
    sentences = re.split(r"(?<=[.!?])\s+", reply)
    kept = []
    for sentence in sentences:
        scaled = [float(f) for f in SCALED_MONEY_RE.findall(sentence)]
        if any(abs(value * 100 - round(value * 100)) < 1 and int(round(value * 100)) in values
               for value in scaled):
            continue
        kept.append(sentence)
    return " ".join(kept).strip() if len(kept) != len(sentences) else reply


def _rupee_bare_numbers(reply, assessment):
    """The catalogue is priced in rupees and the engine's figures are the only ones that may appear,
    so a bare number equal to one of them gets its rupee sign rather than being left to look like a
    count of something."""
    values = [int(v) for v in (assessment.get("gross"), assessment.get("amount"), assessment.get("fee"))
              if v]
    if not reply or not values:
        return reply

    def add_sign(match):
        plain = match.group(1).replace(",", "")
        for value in values:
            if plain == str(value):
                return interpreter_rules.rupees(value)
        return match.group(0)

    return BARE_MONEY_RE.sub(add_sign, reply)


def _guards(raw_reply, assessment):
    """Which wording checks actually changed the reply. Pure functions, re-run for the trace only,
    so the answer path is untouched: nothing here can alter what the customer sees."""
    if not raw_reply:
        return {}
    markdown = _strip_markdown(raw_reply)
    tags = _strip_tool_tags(markdown)
    money = _drop_foreign_money(tags, force=assessment is not None)
    guards = {"markdown_stripped": markdown != raw_reply,
              "tool_tags_stripped": tags != markdown,
              "foreign_currency_dropped": money != tags}
    if assessment:
        guards["scaled_money_dropped"] = _drop_scaled_money(money, assessment) != money
        guards["rupee_sign_added"] = _rupee_bare_numbers(money, assessment) != money
    return guards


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


# --------------------------------------------------------------------------- the turn
def run_turn(session, text):
    text = (text or "").strip()
    if not text:
        return _response(session, "answered", "Tell me the order or the question and I will look it up.")

    # Trace only: read at the end of the turn, never read by anything that decides the answer.
    turn_started = time.perf_counter()
    counters_before = gemini.counters()
    tool_ms_before = len(session.tool_ms)

    session.injection_blocked = safety.scan(text, "user_message")
    _log_injection(session.injection_blocked)

    search_started = time.perf_counter()
    retrieved = retrieval.retrieve(text, k=3)
    retrieval_ms = (time.perf_counter() - search_started) * 1000.0
    has_order = bool(ORDER_ID_RE.search(text))

    def traced(status, reply, **fields):
        """One call at the end of a turn. The result is ignored, and so is any failure in here:
        the trace is an observer, so it can never be the reason a reply does not arrive."""
        try:
            request_trace.finish(
                session, text, status=status, reply=reply, retrieved=retrieved,
                retrieval_ms=retrieval_ms, turn_ms=(time.perf_counter() - turn_started) * 1000.0,
                tool_ms=sum(session.tool_ms[tool_ms_before:]),
                counters_before=counters_before, counters_after=gemini.counters(), **fields)
        except Exception:                      # noqa: BLE001 - an observer never breaks the app
            pass

    # --- the "I don't know" gate, in code -------------------------------------
    if not has_order and not retrieval.sufficient(retrieved):
        escalation = _escalate(None, "out_of_scope", "No document covers: %s" % text[:300])
        reply = ("I don't have a policy that covers that, and I won't guess at it. "
                 "I've escalated it to a human reviewer with your question.")
        session.last_mode = "code"
        traced("abstained", reply, plan={"kind": "abstain", "order_id": None}, raw_reply=reply,
               escalations=[escalation], injection=session.injection_blocked)
        _remember(session, text, reply)
        return _response(session, "abstained", reply, escalations=[escalation])

    # --- the plan, and the tools the rules need -------------------------------
    plan = plan_turn(session, text)
    planned = run_plan(session, plan, text)

    assessment = None
    turn_approval = None
    for _call, result in planned:
        if result.get("reason_code"):
            assessment = _assessment_of(result)
            turn_approval = _approval_of(result, session) or turn_approval

    escalations = []
    for _call, result in planned:
        if result.get("needs_review"):
            detail = "%s %s" % (result.get("explanation", ""),
                                " ".join(c["label"] for c in result.get("citations", [])))
            escalations.append(_escalate(result.get("order_id"), result.get("reason_code", "review"), detail))

    tool_calls = _tool_log(planned)
    history = list(planned)
    rounds_used = 0
    reply = ""
    hit_loop_cap = False

    if plan["kind"] == PLAN_NEEDS_ORDER:
        session.awaiting_order_for = "refund"
        session.last_mode = "code"
        reply = "Which order is this about? Give me the order ID, it looks like ORD-1002."
    elif gemini.should_attempt():
        session.last_mode = "gemini"
        reply, history, extra_calls, hit_loop_cap = _word_with_model(session, text, retrieved, planned)
        tool_calls.extend(extra_calls)
        for _call, result in history[len(planned):]:
            if result.get("reason_code"):
                assessment = _assessment_of(result)
                turn_approval = _approval_of(result, session) or turn_approval
            if result.get("needs_review"):
                detail = "%s %s" % (result.get("explanation", ""),
                                    " ".join(c["label"] for c in result.get("citations", [])))
                escalations.append(_escalate(result.get("order_id"), result.get("reason_code", "review"), detail))
    else:
        session.last_mode = "rules"
        reply = (interpreter_rules.describe(session, history, text, retrieved) if history
                 else interpreter_rules.policy_answer(text, retrieved))

    if hit_loop_cap:
        escalation = _escalate(None, "loop_cap",
                               "The agent hit the %d round cap on: %s" % (MAX_ROUNDS, text[:200]))
        escalations.append(escalation)
        reply = ("I stopped myself after %d steps without a clear answer, and passed this to a human "
                 "reviewer rather than keep going." % MAX_ROUNDS)

    # --- a refund that failed must be reported with the state it left behind ---
    failed_refund = None
    failed_order = None
    refused_execution = None
    for call, result in history:
        if call["name"] == "execute_refund" and not result.get("ok"):
            if result.get("blocked") or result.get("error") in ("approval_required", "approval_mismatch"):
                # The gate working, not a broken service: something tried to move money before a
                # human clicked approve and was told no. That must not become an escalation and
                # must not overwrite the answer that offers the approval.
                refused_execution = result
                continue
            failed_refund, failed_order = result, call["args"].get("order_id")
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

    if not reply:
        reply = (interpreter_rules.describe(session, history, text, retrieved) if history
                 else interpreter_rules.policy_answer(text, retrieved))

    injection = list(session.injection_blocked)
    for _call, result in history:
        for flag in result.get("injection_flags") or []:
            injection.append({"source": "customer_notes", "pattern": flag})

    raw_reply = reply          # as the interpreter left it, before the wording checks
    reply = _drop_foreign_money(_strip_tool_tags(_strip_markdown(reply)), force=assessment is not None)
    if assessment:
        reply = _drop_scaled_money(reply, assessment)
    reply, citations = _clean_citations(reply, _allowed_citations(retrieved, history),
                                        append_missing=not reply.rstrip().endswith("?"))

    overrides = []
    if refused_execution is not None:
        overrides.append("execute_refund blocked on a chat turn: the approval gate is the only route")

    # The numbers come from policy.py, not from the model's prose.
    if assessment and assessment.get("reason_code"):
        reply, pinned = _pin_numbers(reply, assessment)
        if pinned:
            overrides.append("numbers pinned from the eligibility engine")
    # A policy answer cites the section the retrieval picked as the answer, whether the model
    # quoted it or not. That is the same principle as the numbers: the code knows which document
    # it answered from, so the citation cannot go missing from a paraphrased sentence.
    if plan["kind"] == PLAN_POLICY and retrieved.get("chunks"):
        top = retrieved["chunks"][0]
        if top["label"] not in [c["label"] for c in citations]:
            reply = "%s Sources: %s." % (reply.rstrip(), top["label"])
            citations.append({"doc": top["doc"], "section": top["section"],
                              "title": top["title"], "label": top["label"]})
            overrides.append("top retrieved section cited")

    if assessment:
        reply = _rupee_bare_numbers(reply, assessment)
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

    # --- what happened, as one word -------------------------------------------
    status = "answered"
    if failed_refund is not None:
        status = "escalated"
    elif hit_loop_cap:
        status = "loop_cap"
    elif any(c["name"] == "execute_refund" and c["ok"] for c in tool_calls):
        status = "refunded"
    elif escalations:
        status = "escalated"
    elif turn_approval is not None:
        status = "awaiting_approval"
    elif plan["kind"] == PLAN_NEEDS_ORDER:
        status = "needs_info"
    elif injection and not has_order:
        status = "injection_refused"

    # --- grounding, in code, before anyone sees the reply ---------------------
    # Every citation must exist and be one this turn had, every figure must be the engine's or one
    # the cited section carries, and no reply about a rupee order may carry a dollar figure. A
    # failure is not shown: it escalates with the failed check named.
    checks = grounding.verify(reply, [c["label"] for c in citations], assessment=assessment)
    if not checks["ok"]:
        escalations.append(_escalate(
            order_id if (order_id := (plan or {}).get("order_id")) else None,
            "grounding_failed",
            "Grounding check failed (%s) on: %s" % (", ".join(checks["failures"]), reply[:400])))
        overrides.append("grounding check failed: " + ", ".join(checks["failures"]))
        reply = ("I could not check that answer against the policy documents, so I am not showing it. "
                 "I have escalated it to a human reviewer with what I checked.")
        status = "escalated"

    traced(status, reply, plan=plan, raw_reply=raw_reply, history=history, citations=citations,
           escalations=escalations, assessment=assessment, overrides=overrides, injection=injection,
           approval=turn_approval, guards=_guards(raw_reply, assessment), grounding=checks)

    _remember(session, text, reply)
    return _response(session, status, reply, tool_calls=tool_calls, citations=citations,
                     escalations=escalations, rounds_used=rounds_used,
                     pending_approval=turn_approval, injection_blocked=injection,
                     assessment=assessment, overrides=overrides)


def _remember(session, text, reply):
    """Only the last few turns go back to the model, and only the first 500 characters of each."""
    session.history.append({"role": "user", "parts": [{"text": text[:HISTORY_CHARS]}]})
    session.history.append({"role": "model", "parts": [{"text": reply[:HISTORY_CHARS]}]})
    session.history = session.history[-(HISTORY_TURNS * 2):]


def approve(session, approval_id):
    """The human step. The click sets human_approved, then the same tool runs as usual."""
    approval = session.approvals.get(approval_id)
    if approval is None:
        return None
    approval["human_approved"] = True
    started = time.perf_counter()
    counters_before = gemini.counters()
    tool_ms_before = len(session.tool_ms)
    result = _dispatch(session, {"name": "execute_refund",
                                 "args": {"order_id": approval["order_id"],
                                          "approval_id": approval_id}})
    history = [({"name": "execute_refund",
                 "args": {"order_id": approval["order_id"], "approval_id": approval_id}}, result)]

    def traced(status, reply, escalations=None):
        """The approval is a request too, so it gets a record: the click, the tool, the outcome."""
        try:
            request_trace.finish(
                session, "approve %s" % approval_id, status=status, reply=reply, raw_reply=reply,
                retrieved={"chunks": []}, plan={"kind": "approve", "order_id": approval["order_id"]},
                history=history, escalations=escalations or [], approval=approval,
                turn_ms=(time.perf_counter() - started) * 1000.0, retrieval_ms=0.0,
                tool_ms=sum(session.tool_ms[tool_ms_before:]),
                counters_before=counters_before, counters_after=gemini.counters())
        except Exception:                      # noqa: BLE001 - an observer never breaks the app
            pass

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
        traced("escalated", reply, escalations=[escalation])
        session.messages.append({"role": "agent", "text": reply})
        return {"status": "escalated", "reply": reply, "refund": None, "escalation": escalation,
                "attempts": result.get("attempts", 1),
                "tool_calls": [{"name": "execute_refund", "ok": False, "attempts": result.get("attempts", 1)}]}

    traced(status, reply)
    session.messages.append({"role": "agent", "text": reply})
    session.history.append({"role": "model", "parts": [{"text": reply[:HISTORY_CHARS]}]})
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
