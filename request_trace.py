"""A read-only record of how one request reached its answer.

The trace is written once, at the end of a turn, from values the turn has already produced, and
agent.py ignores what it returns. Nothing here sits between a question and an answer: every entry
point catches its own errors, so a broken trace cannot break a reply.

What one turn record holds
  the query, the retrieved sections with their scores, which interpreter answered (code guard,
  rules, or gemini), the plan the code chose, every tool call with its arguments and a summary of
  its result, the retries, whether an approval was required, which wording checks fired in code,
  the final reply, the escalation reason, and the timings.

What it never holds
  API keys or any environment variable, raw customer notes, or the text of any untrusted field.
  Tool results go through _summarise(), which is an allowlist of named fields, not a filter.

The store is a bounded ring buffer in memory, like the sessions: it survives as long as the
process does and no longer. Nothing is written to the database.
"""
import collections
import time

MAX_TURNS = 400            # the whole process, so a long-lived demo cannot grow without limit
MAX_SESSION_TURNS = 40     # per conversation
MAX_SESSIONS = 200         # oldest conversation dropped first

RECORDS = collections.deque(maxlen=MAX_TURNS)
_SESSIONS = collections.OrderedDict()
_COUNT = [0]


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _flat(text):
    """Whitespace-normalised, so a collapsed double space is not reported as a change."""
    return " ".join((text or "").split())


def _summarise(name, result):
    """The part of a tool result the trace shows. Named fields only, never a whole payload."""
    if not isinstance(result, dict):
        return {}
    if name == "lookup_order":
        order = result.get("order") or {}
        return {
            "ok": result.get("ok"),
            "order": {k: order.get(k) for k in
                      ("id", "item", "amount", "region", "status", "delivered_at")},
            "tier": (result.get("account") or {}).get("tier"),
            "shipment_status": (result.get("shipment") or {}).get("status"),
            "prior_refunds": result.get("prior_refunds"),
            "injection_flags": result.get("injection_flags") or [],
        }
    if name == "check_refund_eligibility":
        return {
            "ok": result.get("ok"),
            "eligible": result.get("eligible"),
            "amount": result.get("amount"),
            "fee": result.get("fee"),
            "gross": result.get("gross"),
            "reason_code": result.get("reason_code"),
            "explanation": result.get("explanation"),
            "needs_review": result.get("needs_review"),
            "citations": [c.get("label") for c in (result.get("citations") or [])],
            "checks": [{"rule": c.get("rule"), "outcome": c.get("outcome")}
                       for c in (result.get("checks") or [])],
            "approval": (result.get("approval") or {}).get("approval_id"),
        }
    if name == "execute_refund":
        refund = result.get("refund") or {}
        return {
            "ok": result.get("ok"),
            "status": result.get("status"),
            "error": result.get("error"),
            "detail": result.get("detail"),
            "refund": {k: refund.get(k) for k in ("id", "order_id", "amount", "idempotency_key")},
            "attempt_state": result.get("attempt_state"),
        }
    return {"ok": result.get("ok"), "error": result.get("error"), "detail": result.get("detail")}


def _sections(retrieved):
    """Retrieved sections: the citation label, the title, the score, and a short excerpt."""
    out = []
    for chunk in (retrieved or {}).get("chunks") or []:
        row = {"label": chunk.get("label"), "title": chunk.get("title"),
               "score": chunk.get("score"), "excerpt": (chunk.get("text") or "")[:240]}
        for key in ("keyword_score", "semantic_score", "rerank_score", "superseded"):
            if chunk.get(key) is not None:
                row[key] = chunk[key]
        out.append(row)
    return out


def finish(session, query, status="", reply="", retrieved=None, plan=None, history=None,
           citations=None, escalations=None, assessment=None, overrides=None, injection=None,
           approval=None, guards=None, grounding=None, raw_reply="", retrieval_ms=None,
           turn_ms=None, tool_ms=None, counters_before=None, counters_after=None):
    """Append one turn to the trace. Returns None, and never raises."""
    try:
        _COUNT[0] += 1
        before = counters_before or {}
        after = counters_after or {}
        tokens = None
        if after.get("usage_calls", 0) > before.get("usage_calls", 0):
            # Only when the model really reported usage. Otherwise the field stays empty rather
            # than becoming a guess.
            tokens = {
                "prompt": after.get("prompt_tokens", 0) - before.get("prompt_tokens", 0),
                "output": after.get("output_tokens", 0) - before.get("output_tokens", 0),
                "total": after.get("total_tokens", 0) - before.get("total_tokens", 0),
            }

        calls = []
        for call, result in history or []:
            name = call.get("name")
            calls.append({
                "name": name,
                "args": call.get("args") or {},
                "ok": bool(result.get("ok")),
                "attempts": result.get("attempts", 1),
                "error": result.get("error"),
                "result": _summarise(name, result),
            })

        record = {
            "turn": _COUNT[0],
            "at": _now(),
            "session_id": getattr(session, "id", None),
            "query": query,
            "status": status,
            "mode": getattr(session, "last_mode", None),
            "plan": {"kind": (plan or {}).get("kind"), "order_id": (plan or {}).get("order_id")},
            "retrieval": {
                "ms": round(retrieval_ms, 2) if retrieval_ms is not None else None,
                "method": (retrieved or {}).get("method"),
                "fallback": bool((retrieved or {}).get("fallback")),
                "fallback_reason": (retrieved or {}).get("fallback_reason") or "",
                "coverage": (retrieved or {}).get("coverage"),
                "anchors": (retrieved or {}).get("anchors") or [],
                "sections": _sections(retrieved),
            },
            "grounding": None if grounding is None else {
                "ok": bool(grounding.get("ok")),
                "failures": grounding.get("failures") or [],
                "checks": [{"check": c.get("check"), "ok": c.get("ok"), "detail": c.get("detail")}
                           for c in grounding.get("checks") or []],
            },
            "tool_calls": calls,
            "retries": sum(max(int(c["attempts"]) - 1, 0) for c in calls),
            "approval": None if not approval else {
                "required": True,
                "approval_id": approval.get("approval_id"),
                "order_id": approval.get("order_id"),
                "amount": approval.get("amount"),
                "fee": approval.get("fee"),
                "status": approval.get("status"),
                "human_approved": approval.get("human_approved"),
            },
            "checks": {
                "engine": overrides or [],
                "wording": {k: v for k, v in (guards or {}).items() if v},
                "assessment": None if not assessment else {
                    "reason_code": assessment.get("reason_code"),
                    "eligible": assessment.get("eligible"),
                    "amount": assessment.get("amount"),
                    "fee": assessment.get("fee"),
                },
            },
            "citations": [c.get("label") for c in (citations or [])],
            "escalations": [{"reason_code": e.get("reason_code"), "order_id": e.get("order_id"),
                             "detail": e.get("detail")} for e in (escalations or [])],
            "injection": [{"source": f.get("source"), "pattern": f.get("pattern")}
                          for f in (injection or [])],
            "reply": reply,
            # Only kept when the wording checks really changed something, so the view can show
            # what the interpreter said before the guards ran.
            "raw_reply": raw_reply if _flat(raw_reply) != _flat(reply) else None,
            "timings": {
                "turn_ms": round(turn_ms, 2) if turn_ms is not None else None,
                "retrieval_ms": round(retrieval_ms, 2) if retrieval_ms is not None else None,
                "tool_ms": round(tool_ms, 2) if tool_ms is not None else None,
                "model_ms": round(after.get("ms", 0) - before.get("ms", 0), 2),
                "model_calls": after.get("calls", 0) - before.get("calls", 0),
                "tool_calls": len(calls),
            },
            "tokens": tokens,
        }

        RECORDS.append(record)
        sid = record["session_id"] or "-"
        if sid not in _SESSIONS:
            _SESSIONS[sid] = collections.deque(maxlen=MAX_SESSION_TURNS)
            while len(_SESSIONS) > MAX_SESSIONS:
                _SESSIONS.popitem(last=False)
        _SESSIONS[sid].append(record)
        _SESSIONS.move_to_end(sid)
    except Exception:                       # noqa: BLE001 - a trace must never break a reply
        return None
    return None


def for_session(session_id):
    """Every traced turn for one conversation, oldest first."""
    return list(_SESSIONS.get(session_id) or [])


def sessions():
    """The conversations that have a trace, most recently active first."""
    out = []
    for sid, turns in reversed(list(_SESSIONS.items())):
        out.append({"session_id": sid, "turns": len(turns),
                    "last_at": turns[-1]["at"] if turns else None,
                    "last_mode": turns[-1]["mode"] if turns else None,
                    "last_query": turns[-1]["query"] if turns else None})
    return out


def all_records():
    return list(RECORDS)
