"""OpsLedger: one FastAPI app, one page, one SQLite file.

Run it with:  uvicorn app:app
Deploy it with: uvicorn app:app --host 0.0.0.0 --port $PORT   (see render.yaml)
"""
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import agent
import db
import embeddings
import gemini
import metrics
import request_trace
import retrieval

BASE = Path(__file__).parent
BUILD = "plan-8"          # bumped when the shape of the agent changes; /api/healthz reports it
app = FastAPI(title="OpsLedger")
SESSIONS = {}

db.init_db()          # creating the schema and seeding it is part of starting the app
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


@app.get("/")
def index():
    return FileResponse(str(BASE / "static" / "index.html"))


@app.get("/api/session")
def new_session():
    session = agent.Session()
    SESSIONS[session.id] = session
    return {"session_id": session.id, "chaos": session.chaos}


class ChatBody(BaseModel):
    session_id: str = ""
    message: str


@app.post("/api/chat")
def chat(body: ChatBody):
    session = SESSIONS.get(body.session_id)
    if session is None:
        session = agent.Session(body.session_id or None)
        SESSIONS[session.id] = session
    return agent.run_turn(session, body.message)


class ApproveBody(BaseModel):
    session_id: str
    approval_id: str


@app.post("/api/approve")
def approve(body: ApproveBody):
    session = SESSIONS.get(body.session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="unknown session")
    out = agent.approve(session, body.approval_id)
    if out is None:
        raise HTTPException(status_code=404, detail="unknown approval")
    return out


class ChaosBody(BaseModel):
    session_id: str
    enabled: bool


@app.post("/api/chaos")
def chaos(body: ChaosBody):
    session = SESSIONS.get(body.session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="unknown session")
    session.chaos = body.enabled
    session.chaos_lookup_failures = 0
    session.chaos_refund_timeouts = 0
    return {"chaos": session.chaos}


class ResetBody(BaseModel):
    session_id: str = ""


@app.post("/api/reset")
def reset(body: ResetBody):
    old = SESSIONS.pop(body.session_id, None)
    session = agent.Session()
    SESSIONS[session.id] = session
    return {"session_id": session.id, "chaos": session.chaos, "dropped": old is not None}


@app.get("/api/state")
def state():
    """Read-only view of the database, so a reviewer can check the agent did what it said."""
    conn = db.connect()
    try:
        orders = [dict(r) for r in conn.execute(
            "SELECT o.id, o.item, o.amount, o.region, o.status, o.delivered_at, o.customer_notes,"
            " a.name AS account, a.tier FROM orders o JOIN accounts a ON a.id = o.account_id"
            " ORDER BY o.id").fetchall()]
        refunds = [dict(r) for r in conn.execute(
            "SELECT id, order_id, amount, fee, status, idempotency_key, created_at"
            " FROM refunds ORDER BY id DESC").fetchall()]
        escalations = [dict(r) for r in conn.execute(
            "SELECT id, order_id, reason_code, detail, created_at FROM escalations ORDER BY id DESC LIMIT 20").fetchall()]
        attempts = [dict(r) for r in conn.execute(
            "SELECT idempotency_key, order_id, amount, step, error, updated_at"
            " FROM refund_attempts ORDER BY id DESC LIMIT 20").fetchall()]
        events = conn.execute("SELECT COUNT(*) AS n FROM security_events").fetchone()["n"]
        counts = {
            "orders": len(orders),
            "refunds": len(refunds),
            "refunded_total": sum(r["amount"] for r in refunds),
            "escalations": len(escalations),
            "security_events": events,
        }
    finally:
        conn.close()
    return {"orders": orders, "refunds": refunds, "escalations": escalations,
            "refund_attempts": attempts, "counts": counts,
            **gemini.status()}


@app.get("/api/order/{order_id}")
def order_detail(order_id: str):
    """One order with its shipment, account and refunds. Used by the eval runner, local or remote."""
    conn = db.connect()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise HTTPException(status_code=404, detail="unknown order")
        account = conn.execute("SELECT * FROM accounts WHERE id = ?", (order["account_id"],)).fetchone()
        shipment = conn.execute("SELECT * FROM shipments WHERE order_id = ?", (order_id,)).fetchone()
        refunds = [dict(r) for r in conn.execute(
            "SELECT id, order_id, amount, fee, reason, status, idempotency_key, created_at"
            " FROM refunds WHERE order_id = ?", (order_id,)).fetchall()]
        attempts = [dict(r) for r in conn.execute(
            "SELECT idempotency_key, step, error, updated_at FROM refund_attempts WHERE order_id = ?",
            (order_id,)).fetchall()]
    finally:
        conn.close()
    return {
        "order": {k: order[k] for k in order.keys()},
        "account": {k: account[k] for k in account.keys()} if account else None,
        "shipment": {k: shipment[k] for k in shipment.keys()} if shipment else None,
        "refunds": refunds,
        "refund_attempts": attempts,
    }


@app.post("/api/demo/reseed")
def demo_reseed():
    """Wipe the demo data and load the seed again.

    It exists so the eval suite can be re-run against a deployment, where the C cases need
    orders that have not been refunded yet. It is not linked from the page.
    """
    conn = db.connect()
    try:
        for table in ("refunds", "refund_attempts", "escalations", "security_events",
                      "tool_log", "shipments", "orders", "accounts"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
        import seed
        seed.seed(conn)
        conn.commit()
        counts = {
            "orders": conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"],
            "refunds": conn.execute("SELECT COUNT(*) AS n FROM refunds").fetchone()["n"],
        }
    finally:
        conn.close()
    SESSIONS.clear()
    return {"reseeded": True, **counts}


@app.get("/api/debug/model")
def debug_model(model: str = "", timeout: float = 45.0, all_models: bool = False):
    """One real call to Gemini, with the status, the time it took and the first 400 characters back.

    This exists because a read timeout, a bad model name, a bad key and a bad request body all look
    the same from the outside. Add ?all_models=true to try every name in the fallback list.
    """
    return gemini.probe(model=model or None, read_timeout=min(max(timeout, 5.0), 120.0),
                        all_models=all_models)


# --------------------------------------------------------------------------- the trace and metrics
# Read-only, and deliberately outside the chat path: nothing here can change a reply. Both routes
# only read memory that agent.py already wrote, and neither takes a body or a mutation.
@app.get("/trace")
def trace_page():
    """The trace view: one request, from the question to the answer, plus the metrics summary."""
    return FileResponse(str(BASE / "static" / "trace.html"))


@app.get("/api/trace")
def trace_sessions():
    """The conversations that have a trace, most recent first."""
    return {"sessions": request_trace.sessions()}


@app.get("/api/trace/{session_id}")
def trace_session(session_id: str):
    """Every traced turn of one conversation, oldest first. No keys, no env, no customer notes."""
    return {"session_id": session_id, "turns": request_trace.for_session(session_id)}


@app.get("/api/metrics")
def metrics_summary():
    """Latency percentiles and call counts, overall and split by the mode that answered."""
    return metrics.summarise()


@app.get("/api/healthz")
def healthz():
    conn = db.connect()
    try:
        orders = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]
    finally:
        conn.close()
    return {
        "ok": True,
        "build": BUILD,
        "time": datetime.now().isoformat(timespec="seconds"),
        "orders": orders,
        "policy_documents": len({c["doc"] for c in retrieval.CHUNKS}),
        "policy_sections": len(retrieval.CHUNKS),
        "model_mode": gemini.mode(),
        "model": gemini.model_name() if gemini.enabled() else None,
        "model_error": gemini.last_error(),
        "cooldown_remaining": gemini.status()["cooldown_remaining"],
        "loop_cap": agent.MAX_ROUNDS,
        "blocked_executions": agent.BLOCKED_EXECUTIONS,
        "retrieval_mode": retrieval.MODE,
        "retrieval_vectors": embeddings.status(),
    }
