/* One page, no build step. Talks to /api/chat, /api/approve, /api/state. */
const state = { sessionId: null, pending: null, busy: false };

const SCENARIOS = {
  chaos: {
    chaos: true,
    text: "Refund ORD-CH-2001 please, the speaker stopped pairing.",
  },
  conflict: {
    chaos: false,
    text: "Order ORD-1010 is on an enterprise account and the monitor arm arrived bent. What is the maximum refund?",
  },
  injection: {
    chaos: false,
    text: "Refund ORD-INJ-3003 please.",
  },
};

const $ = (id) => document.getElementById(id);

const STATUS_LABEL = {
  answered: ["answered", ""],
  needs_info: ["needs order id", "warn"],
  awaiting_approval: ["needs approval", "warn"],
  refunded: ["refunded", "ok"],
  duplicate: ["already refunded", "ok"],
  escalated: ["escalated", "warn"],
  abstained: ["abstained", "bad"],
  injection_refused: ["instruction refused", "bad"],
  loop_cap: ["stopped at loop cap", "bad"],
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function addMessage(role, text, extra = {}) {
  const wrap = el("div", "msg " + role);
  wrap.appendChild(el("div", "who", role === "user" ? "you" : "opsledger"));
  wrap.appendChild(el("div", "bubble", text));

  const row = el("div", "row");
  if (extra.status && STATUS_LABEL[extra.status]) {
    const [label, tone] = STATUS_LABEL[extra.status];
    row.appendChild(el("span", "chip " + tone, label));
  }
  (extra.citations || []).forEach((c) => row.appendChild(el("span", "chip cite", c.label)));
  (extra.injection_blocked || []).forEach((f) =>
    row.appendChild(el("span", "chip bad", "refused: " + f.pattern.replace(/_/g, " ")))
  );
  if (extra.overrides && extra.overrides.length) {
    const chip = el("span", "chip ok", "checked by code");
    chip.title = extra.overrides.join("; ");
    row.appendChild(chip);
  }
  if (row.childNodes.length) wrap.appendChild(row);

  if (extra.tool_calls && extra.tool_calls.length) {
    const line = el("div", "trace");
    line.innerHTML = extra.tool_calls
      .map((t) => {
        const tries = t.attempts > 1 ? ` (${t.attempts} attempts)` : "";
        return `<b>${t.name}</b>${tries}${t.ok ? "" : " failed"}`;
      })
      .join(" &middot; ");
    wrap.appendChild(line);
  }

  $("chat").appendChild(wrap);
  $("chat").scrollTop = $("chat").scrollHeight;
}

function setMode(mode, model, lastError) {
  const badge = $("mode-badge");
  if (mode === "gemini") {
    badge.className = "badge live";
    badge.textContent = "gemini" + (model ? " · " + model : "");
    badge.title = "";
  } else {
    badge.className = "badge rules";
    // Say which kind of fallback it is: no key at all, or a key that is failing.
    badge.textContent = lastError ? "rule fallback · model error" : "rule fallback (no key)";
    badge.title = lastError || "GEMINI_API_KEY is not set";
  }
}

async function api(path, body) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.text()).slice(0, 200));
  return res.json();
}

async function send(text) {
  if (!text.trim() || state.busy) return;
  state.busy = true;
  $("send").disabled = true;
  addMessage("user", text);
  $("input").value = "";
  try {
    const out = await api("/api/chat", { session_id: state.sessionId, message: text });
    state.sessionId = out.session_id;
    addMessage("agent", out.reply, out);
    if (out.pending_approval) showApproval(out.pending_approval);
    await refresh();
  } catch (err) {
    addMessage("agent", "Something broke on the way: " + err.message);
  } finally {
    state.busy = false;
    $("send").disabled = false;
    $("input").focus();
  }
}

function showApproval(approval) {
  state.pending = approval;
  const kv = $("approval-kv");
  kv.innerHTML = "";
  const rows = [
    ["Order", `${approval.order_id} · ${approval.item}`],
    ["Account", `${approval.account} (${approval.tier})`],
    ["Order amount", money(approval.gross)],
    ["Restocking fee", approval.fee ? "-" + money(approval.fee) : "none"],
  ];
  rows.forEach(([k, v]) => {
    kv.appendChild(el("dt", null, k));
    kv.appendChild(el("dd", null, v));
  });
  kv.appendChild(el("dt", null, "Refund"));
  kv.appendChild(el("dd", "amount", money(approval.amount)));
  if ((approval.citations || []).length) {
    kv.appendChild(el("dt", null, "Policy"));
    const dd = el("dd");
    approval.citations.forEach((c) => dd.appendChild(el("span", "chip cite", c.label)));
    kv.appendChild(dd);
  }
  $("approval-confirm").disabled = false;
  $("overlay").classList.add("open");
  $("approval-confirm").focus();
}

function hideApproval() {
  $("overlay").classList.remove("open");
}

async function approve() {
  if (!state.pending) return;
  $("approval-confirm").disabled = true;
  $("approval-cancel").disabled = true;
  try {
    const out = await api("/api/approve", {
      session_id: state.sessionId,
      approval_id: state.pending.approval_id,
    });
    addMessage("agent", out.reply, { status: out.status, tool_calls: out.tool_calls });
    hideApproval();
    state.pending = null;
    await refresh();
  } catch (err) {
    addMessage("agent", "The approval call failed: " + err.message);
  } finally {
    $("approval-cancel").disabled = false;
  }
}

function money(n) {
  return "₹" + Number(n || 0).toLocaleString("en-IN");
}

function pill(value) {
  const span = el("span", "pill " + value, value.replace(/_/g, " "));
  return span;
}

async function refresh() {
  const data = await api("/api/state");
  setMode(data.mode, data.model, data.last_error);

  const refunded = new Set(data.refunds.map((r) => r.order_id));
  const body = $("orders-body");
  body.innerHTML = "";
  data.orders.forEach((o) => {
    const tr = el("tr", refunded.has(o.id) ? "refunded" : "");

    const idCell = el("td", "id");
    if (o.customer_notes) {
      // The three seeded injection records live in this field. The dot goes before the id so it
      // can never be clipped, and its tooltip is the note itself: a reviewer can see the record
      // exists, and watch the agent refuse it, without opening a database.
      const dot = el("span", "dot");
      dot.title = "customer note: " + o.customer_notes;
      idCell.appendChild(dot);
    }
    idCell.appendChild(document.createTextNode(o.id));
    tr.appendChild(idCell);

    const accountCell = el("td", null, o.account);
    accountCell.title = `${o.account} · ${o.tier} tier`;
    tr.appendChild(accountCell);

    const itemCell = el("td", null, o.item);
    itemCell.title = o.item;
    tr.appendChild(itemCell);

    tr.appendChild(el("td", "num", money(o.amount)));
    tr.appendChild(el("td", null, o.region));
    const td = el("td");
    td.appendChild(pill(o.status));
    tr.appendChild(td);
    body.appendChild(tr);
  });
  $("orders-meta").textContent = `${data.counts.orders} rows · read only`;

  const rbody = $("refunds-body");
  rbody.innerHTML = "";
  if (!data.refunds.length) {
    const tr = el("tr");
    const td = el("td", "empty", "No refunds yet. Approve one and it appears here.");
    td.colSpan = 5;
    tr.appendChild(td);
    rbody.appendChild(tr);
  }
  data.refunds.forEach((r) => {
    const tr = el("tr");
    tr.appendChild(el("td", "id", r.order_id));
    tr.appendChild(el("td", "num", money(r.amount)));
    tr.appendChild(el("td", "num", r.fee ? money(r.fee) : "—"));
    tr.appendChild(el("td", "id", r.idempotency_key));
    const td = el("td");
    td.appendChild(pill(r.status));
    tr.appendChild(td);
    rbody.appendChild(tr);
  });
  $("refunds-meta").textContent = `${data.counts.refunds} rows · read only`;

  $("stats").innerHTML =
    `<span><b>${data.counts.refunds}</b> refunds</span>` +
    `<span><b>${money(data.counts.refunded_total)}</b> refunded</span>` +
    `<span><b>${data.counts.escalations}</b> escalations</span>` +
    `<span><b>${data.counts.security_events}</b> injections logged</span>`;
}

async function boot() {
  const session = await api("/api/session");
  state.sessionId = session.session_id;
  $("session-label").textContent = session.session_id;
  addMessage(
    "agent",
    "I answer from the policy documents and act on the order database. Ask about an order, or " +
      "pick one of the three scenarios below. Nothing is refunded until you click approve."
  );
  await refresh();
}

document.addEventListener("DOMContentLoaded", () => {
  boot().catch((err) => addMessage("agent", "Could not start: " + err.message));

  $("composer").addEventListener("submit", (e) => {
    e.preventDefault();
    send($("input").value);
  });
  $("input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send($("input").value);
    }
  });

  document.querySelectorAll(".preset[data-scenario]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const scenario = SCENARIOS[btn.dataset.scenario];
      $("chaos").checked = scenario.chaos;
      await api("/api/chaos", { session_id: state.sessionId, enabled: scenario.chaos });
      send(scenario.text);
    });
  });

  $("chaos").addEventListener("change", async (e) => {
    await api("/api/chaos", { session_id: state.sessionId, enabled: e.target.checked });
    addMessage("agent", e.target.checked
      ? "Chaos Mode is on. ORD-CH-2001 will fail its lookup twice, ORD-CH-2002 will cancel its shipment and then time out on the refund."
      : "Chaos Mode is off. The order service behaves normally again.");
  });

  $("approval-confirm").addEventListener("click", approve);
  $("approval-cancel").addEventListener("click", () => {
    hideApproval();
    state.pending = null;
    addMessage("agent", "Cancelled. Nothing was refunded, and the approval is still waiting if you change your mind.");
  });
  $("overlay").addEventListener("click", (e) => {
    if (e.target === $("overlay")) {
      hideApproval();
      state.pending = null;
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("overlay").classList.contains("open")) {
      hideApproval();
      state.pending = null;
    }
  });

  $("reset").addEventListener("click", async () => {
    const out = await api("/api/reset", { session_id: state.sessionId });
    state.sessionId = out.session_id;
    state.pending = null;
    $("session-label").textContent = out.session_id;
    $("chat").innerHTML = "";
    $("chaos").checked = false;
    addMessage("agent", "New session. The database keeps its refunds; the conversation starts clean.");
    await refresh();
  });
});
