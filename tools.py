"""The three tools the agent may call, and the retry wrapper around them.

They are typed with pydantic, so a bad argument is rejected before it reaches SQL. The model
never supplies an amount: check_refund_eligibility gets it from policy.py, and execute_refund
takes it from the approval record that a human clicked.
"""
import json
import time
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field, ValidationError

import chaos
import db
import policy
import safety

MAX_ATTEMPTS = 3          # retries with backoff, then give up and escalate
BACKOFF_BASE = 0.2        # 0.2s, then 0.4s


class LookupOrderArgs(BaseModel):
    order_id: str = Field(..., min_length=4, max_length=24, pattern=r"^ORD-[A-Z0-9-]+$")


class EligibilityArgs(BaseModel):
    order_id: str = Field(..., min_length=4, max_length=24, pattern=r"^ORD-[A-Z0-9-]+$")
    reason: str = Field("", max_length=400)


class ExecuteRefundArgs(BaseModel):
    order_id: str = Field(..., min_length=4, max_length=24, pattern=r"^ORD-[A-Z0-9-]+$")
    approval_id: str = Field(..., min_length=6, max_length=64)


ARGS = {
    "lookup_order": LookupOrderArgs,
    "check_refund_eligibility": EligibilityArgs,
    "execute_refund": ExecuteRefundArgs,
}

# Sent to Gemini as function declarations. Mirrors the pydantic models above.
DECLARATIONS = [
    {
        "name": "lookup_order",
        "description": "Read one order with its account tier, shipment status and any past refunds.",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID such as ORD-1002."},
            },
            "required": ["order_id"],
        },
    },
    {
        "name": "check_refund_eligibility",
        "description": (
            "Run the refund rules for an order and get the amount, the reason code and the policy "
            "citations. Use this for every amount you quote."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID such as ORD-1002."},
                "reason": {"type": "string", "description": "What the customer says is wrong, in their words."},
            },
            "required": ["order_id"],
        },
    },
    {
        "name": "execute_refund",
        "description": (
            "Issue the refund for an approval a human has clicked. Refuses without one. "
            "Takes no amount: the amount comes from the approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Order ID the approval is for."},
                "approval_id": {"type": "string", "description": "The approval id from check_refund_eligibility."},
            },
            "required": ["order_id", "approval_id"],
        },
    },
]

TOOL_NAMES = tuple(ARGS.keys())


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _fetch_order(conn, order_id):
    row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return dict(row) if row else None


def _fetch_account(conn, account_id):
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return dict(row) if row else None


def _refunds_for_order(conn, order_id):
    return conn.execute(
        "SELECT COUNT(*) AS n FROM refunds WHERE order_id = ?", (order_id,)
    ).fetchone()["n"]


def _refunds_last_30d(conn, account_id):
    since = (date.today() - timedelta(days=30)).isoformat()
    return conn.execute(
        "SELECT COUNT(*) AS n FROM refunds r JOIN orders o ON o.id = r.order_id "
        "WHERE o.account_id = ? AND r.created_at >= ?",
        (account_id, since),
    ).fetchone()["n"]


def lookup_order(conn, session, args):
    """Tool 1: order lookup. Read only."""
    # Chaos Mode: a temporary upstream failure, so the retry path has something to retry.
    if session.chaos and args.order_id == chaos.LOOKUP_503_ORDER and session.chaos_lookup_failures < chaos.LOOKUP_FAILURES:
        session.chaos_lookup_failures += 1
        raise chaos.TransientError("orders service returned 503")

    order = _fetch_order(conn, args.order_id)
    if order is None:
        return {"ok": False, "error": "not_found", "detail": "No order with id %s." % args.order_id}

    account = _fetch_account(conn, order["account_id"])
    shipment = conn.execute(
        "SELECT carrier, tracking_no, status FROM shipments WHERE order_id = ?", (order["id"],)
    ).fetchone()

    # Notes are written by customers. Scan them here, in code, and log anything that looks like
    # an instruction. The model gets them wrapped, never as instructions.
    findings = safety.scan(order.get("customer_notes", ""), "customer_notes")
    safety.record(conn, findings, order["id"])

    return {
        "ok": True,
        "order": {
            "id": order["id"],
            "item": order["item"],
            "amount": order["amount"],
            "region": order["region"],
            "status": order["status"],
            "ordered_at": order["ordered_at"],
            "delivered_at": order["delivered_at"],
        },
        "account": {
            "name": account["name"],
            "tier": account["tier"],
            "billing_country": account["billing_country"],
        },
        "shipment": dict(shipment) if shipment else None,
        "prior_refunds": _refunds_for_order(conn, order["id"]),
        "untrusted_notes": {
            "customer_notes": safety.wrap_untrusted("customer_notes", order.get("customer_notes", "")),
        },
        "injection_flags": [f["pattern"] for f in findings],
    }


def check_refund_eligibility(conn, session, args):
    """Tool 2: eligibility engine. All the maths happens in policy.py."""
    order = _fetch_order(conn, args.order_id)
    if order is None:
        return {"ok": False, "error": "not_found", "detail": "No order with id %s." % args.order_id}

    account = _fetch_account(conn, order["account_id"])
    result = policy.evaluate(
        order=order,
        account=account,
        prior_refunds=_refunds_for_order(conn, order["id"]),
        refunds_last_30d=_refunds_last_30d(conn, account["id"]),
        reason=args.reason,
    )
    result["ok"] = True
    result["order_id"] = order["id"]

    # An eligible refund becomes a pending approval. It cannot be executed until a human clicks.
    if result["eligible"]:
        approval = session.new_approval(order, account, result, args.reason)
        result["approval"] = {
            "approval_id": approval["approval_id"],
            "amount": approval["amount"],
            "state": "waiting for a human to approve",
        }
    return result


def execute_refund(conn, session, args):
    """Tool 3: refund executor.

    Refuses without a human approved approval id, and takes no amount from the caller. The
    idempotency key lives on the approval, so a retry or a double click lands on the same key
    and the UNIQUE index in the schema stops the second refund.
    """
    approval = session.approvals.get(args.approval_id)
    if approval is None:
        return {"ok": False, "error": "approval_required",
                "detail": "There is no approval with that id. A human has to approve the refund first."}
    if approval["order_id"] != args.order_id:
        return {"ok": False, "error": "approval_mismatch",
                "detail": "That approval is for %s, not %s." % (approval["order_id"], args.order_id)}
    if not approval["human_approved"]:
        return {"ok": False, "error": "approval_required",
                "detail": "The approval exists but nobody has clicked approve yet."}

    key = approval["idempotency_key"]

    existing = conn.execute("SELECT * FROM refunds WHERE idempotency_key = ?", (key,)).fetchone()
    if existing:
        return {"ok": True, "status": "duplicate", "detail": "This refund was already issued.",
                "refund": dict(existing)}

    attempt = conn.execute(
        "SELECT * FROM refund_attempts WHERE idempotency_key = ?", (key,)
    ).fetchone()
    if attempt is None:
        conn.execute(
            "INSERT INTO refund_attempts (idempotency_key, order_id, amount, step, error, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (key, args.order_id, approval["amount"], "started", None, _now(), _now()),
        )
        conn.commit()
        step = "started"
    else:
        step = attempt["step"]

    # Step 1: cancel a live shipment before the money moves, so a cancelled order never ships.
    if step in ("started", "failed"):
        shipment = conn.execute(
            "SELECT * FROM shipments WHERE order_id = ?", (args.order_id,)
        ).fetchone()
        if shipment and shipment["status"] == "in_transit":
            conn.execute("UPDATE shipments SET status = 'cancelled' WHERE order_id = ?", (args.order_id,))
            conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (args.order_id,))
            conn.commit()
            step = "shipment_cancelled"
        else:
            step = "ready"
        conn.execute(
            "UPDATE refund_attempts SET step = ?, updated_at = ? WHERE idempotency_key = ?",
            (step, _now(), key),
        )
        conn.commit()

    # Step 2: the refund call itself. Chaos Mode fails this call rather than the shipment step,
    # so a retry has to resume from the attempt row instead of starting the whole thing again.
    if session.chaos and args.order_id == chaos.REFUND_TIMEOUT_ORDER and session.chaos_refund_timeouts < chaos.REFUND_TIMEOUTS:
        session.chaos_refund_timeouts += 1
        conn.execute(
            "UPDATE refund_attempts SET error = ?, updated_at = ? WHERE idempotency_key = ?",
            ("refund gateway timed out", _now(), key),
        )
        conn.commit()
        raise chaos.TransientError("refund gateway timed out")

    # Step 3: write the refund. The unique idempotency key is the last line of defence.
    try:
        conn.execute(
            "INSERT INTO refunds (order_id, amount, fee, reason, status, idempotency_key, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (args.order_id, approval["amount"], approval["fee"], approval["reason"] or "customer request",
             "executed", key, _now()),
        )
        conn.execute(
            "UPDATE refund_attempts SET step = 'refunded', error = NULL, updated_at = ? WHERE idempotency_key = ?",
            (_now(), key),
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - a unique clash here means somebody already refunded
        conn.rollback()
        existing = conn.execute("SELECT * FROM refunds WHERE idempotency_key = ?", (key,)).fetchone()
        if existing:
            return {"ok": True, "status": "duplicate", "detail": "This refund was already issued.",
                    "refund": dict(existing)}
        conn.execute(
            "UPDATE refund_attempts SET step = 'failed', error = ?, updated_at = ? WHERE idempotency_key = ?",
            (str(exc)[:200], _now(), key),
        )
        conn.commit()
        return {"ok": False, "error": "write_failed", "detail": str(exc)[:200]}

    refund = conn.execute("SELECT * FROM refunds WHERE idempotency_key = ?", (key,)).fetchone()
    approval["status"] = "executed"
    return {"ok": True, "status": "refunded", "refund": dict(refund)}


HANDLERS = {
    "lookup_order": lookup_order,
    "check_refund_eligibility": check_refund_eligibility,
    "execute_refund": execute_refund,
}


def dispatch(session, name, raw_args):
    """Validate, then call, with retries on transient failures. Never raises: a failed tool is a
    result the agent has to deal with, not an exception that kills the turn."""
    started = time.time()
    if name not in HANDLERS:
        return {"ok": False, "error": "unknown_tool", "detail": "No tool called %s." % name}

    try:
        args = ARGS[name](**raw_args)
    except ValidationError as exc:
        return {"ok": False, "error": "bad_arguments", "detail": exc.errors()[:2]}

    conn = db.connect()
    attempts = 0
    result = None
    try:
        for attempt in range(MAX_ATTEMPTS):
            attempts += 1
            try:
                result = HANDLERS[name](conn, session, args)
                break
            except chaos.TransientError as exc:
                if attempt == MAX_ATTEMPTS - 1:
                    result = _transient_failure(conn, name, args, attempts, str(exc))
                    break
                time.sleep(BACKOFF_BASE * (2 ** attempt))
        conn.execute(
            "INSERT INTO tool_log (session_id, name, args, ok, attempts, ms, created_at) VALUES (?,?,?,?,?,?,?)",
            (session.id, name, json.dumps(raw_args)[:400], 1 if result.get("ok") else 0,
             attempts, int((time.time() - started) * 1000), _now()),
        )
        conn.commit()
    finally:
        conn.close()

    result["attempts"] = attempts
    result["tool"] = name
    return result


def _transient_failure(conn, name, args, attempts, detail):
    """Out of retries. Report the state the change was left in, so nobody has to guess."""
    attempt = conn.execute(
        "SELECT step, error FROM refund_attempts WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (args.order_id,),
    ).fetchone()
    return {
        "ok": False,
        "error": "transient_failure",
        "detail": "%s failed %d times: %s" % (name, attempts, detail),
        "attempt_state": dict(attempt) if attempt else None,
    }
