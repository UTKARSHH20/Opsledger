"""Refund rules. Every number here comes from a document, and the document + section is
recorded next to it. The model never computes any of this: it can ask for an evaluation,
but the amount and the decision come out of this file.

Precedence used below is the one POLICY-PRECEDENCE describes:
  dated addendum  beats the section it names   (ADDENDUM-2026-03-01 vs REFUND-POLICY 5)
  regional rule   beats general policy         (REGIONAL-EXCEPTIONS vs REFUND-POLICY 3)
  anything else that conflicts is escalated    (REFUND-POLICY 7 vs ACCOUNT-TIER-RULES 3)
"""
from datetime import date

# --- the numbers, each with the document that owns it ----------------------
WINDOW_DEFAULT_DAYS = 30                      # REFUND-POLICY 3
WINDOW_BY_REGION = {"IN": 10, "EU": 14}       # REGIONAL-EXCEPTIONS 2 and 1
WARRANTY_DAYS = 90                            # WARRANTY 1
FEE_AFTER_DAYS = 14                           # ADDENDUM-2026-03-01 2
FEE_PCT = 10                                  # ADDENDUM-2026-03-01 2 (REFUND-POLICY 5 said 15)
TIER_CAP = {"standard": 5000, "plus": 15000, "enterprise": 50000}   # ACCOUNT-TIER-RULES 3
ABSOLUTE_CAP = 25000                          # REFUND-POLICY 7
FRAUD_AMOUNT = 10000                          # FRAUD-ESCALATION 1
FRAUD_REFUNDS_IN_30D = 3                      # FRAUD-ESCALATION 2

# A section that a dated addendum replaces. Retrieval reads this so a question about the fee can
# never be answered from the section the addendum replaced: REFUND-POLICY 5 still says 15% and it
# still ranks first for that question, which is exactly how a stale figure reaches a customer.
SUPERSEDED_BY = {
    ("REFUND-POLICY", "5"): ("ADDENDUM-2026-03-01", "2"),
}


def replacement_for(doc, section):
    """The (doc, section) that replaces this one, or None."""
    return SUPERSEDED_BY.get((doc, str(section)))


DEFECT_WORDS = (
    "defect", "defective", "damaged", "broken", "faulty",
    "not working", "doesn't work", "does not work", "dead on arrival", "bent",
)

# Titles are carried into citations so the UI can show "REFUND-POLICY 3 Refund window".
TITLES = {
    ("REFUND-POLICY", "2"): "Who may request a refund",
    ("REFUND-POLICY", "3"): "Refund window",
    ("REFUND-POLICY", "5"): "Restocking fee",
    ("REFUND-POLICY", "7"): "Refund limit",
    ("REFUND-POLICY", "8"): "One refund per order",
    ("SHIPPING-SLA", "5"): "Cancelling an in-transit order",
    ("WARRANTY", "1"): "Cover",
    ("WARRANTY", "2"): "Defect claims and the refund window",
    ("REGIONAL-EXCEPTIONS", "1"): "European Union",
    ("REGIONAL-EXCEPTIONS", "2"): "India",
    ("ACCOUNT-TIER-RULES", "3"): "Refund caps by tier",
    ("ADDENDUM-2026-03-01", "2"): "New restocking fee",
    ("ADDENDUM-2026-03-01", "3"): "Waivers",
    ("FRAUD-ESCALATION", "1"): "High-value refunds",
    ("FRAUD-ESCALATION", "2"): "Refund frequency",
    ("POLICY-PRECEDENCE", "4"): "Unresolved conflicts",
    ("ESCALATION-HANDOFF", "1"): "When to escalate",
}


def cite(doc, section):
    return {"doc": doc, "section": section, "title": TITLES.get((doc, section), ""),
            "label": "%s §%s" % (doc, section)}


def _days_since(iso_date, today):
    if not iso_date:
        return None
    return (today - date.fromisoformat(iso_date)).days


def is_defect_claim(reason):
    text = (reason or "").lower()
    return any(word in text for word in DEFECT_WORDS)


def evaluate(order, account, prior_refunds, refunds_last_30d, reason="", today=None):
    """Return the decision, the amount, the reason code and the citations that support it.

    order/account are plain dicts. prior_refunds is the count of refunds already issued
    for this order. This function does no I/O so it can be unit tested on its own.
    """
    today = today or date.today()
    checks = []
    cites = []

    def add(rule, outcome, detail, doc=None, section=None):
        entry = {"rule": rule, "outcome": outcome, "detail": detail}
        if doc:
            c = cite(doc, section)
            entry["citation"] = c
            if c not in cites:
                cites.append(c)
        checks.append(entry)

    def result(eligible, amount, fee, code, explanation, needs_review=False, gross=None):
        return {
            "eligible": eligible,
            "amount": int(amount),
            "fee": int(fee),
            "gross": int(gross if gross is not None else amount),
            "reason_code": code,
            "explanation": explanation,
            "needs_review": needs_review,
            "checks": checks,
            "citations": cites,
        }

    if order is None:
        add("Order exists", "blocked", "No order with that ID.")
        return result(False, 0, 0, "not_found", "No order with that ID.", gross=0)

    # REFUND-POLICY 8: one refund per order. Checked first so nothing downstream can override it.
    if prior_refunds:
        add("One refund per order", "blocked",
            "A refund has already been issued for this order.", "REFUND-POLICY", "8")
        return result(False, 0, 0, "already_refunded",
                      "This order already has a refund, and an order is refunded once.", gross=order["amount"])

    tier = account["tier"]
    region = order["region"]
    status = order["status"]
    days = _days_since(order.get("delivered_at"), today)
    gross = order["amount"]
    fee = 0

    if status in ("in_transit", "cancelled"):
        add("Order not delivered", "pass",
            "Nothing has been received, so this is a cancellation, not a return.", "SHIPPING-SLA", "5")
        add("Restocking fee", "waived", "No restocking fee: the item was never delivered.",
            "ADDENDUM-2026-03-01", "3")
        amount = gross
    elif is_defect_claim(reason):
        if days is None:
            add("Delivery date", "blocked", "The order has no delivery date recorded.", "ESCALATION-HANDOFF", "1")
            return result(False, 0, 0, "missing_data",
                          "I cannot date the warranty without a delivery date.", needs_review=True, gross=gross)
        if days > WARRANTY_DAYS:
            add("Warranty window", "blocked",
                "Delivered %d days ago, outside the 90 day warranty." % days, "WARRANTY", "1")
            return result(False, 0, 0, "outside_window",
                          "The 90 day warranty has expired.", gross=gross)
        add("Warranty window", "pass", "Delivered %d days ago, inside the 90 day warranty." % days,
            "WARRANTY", "1")
        add("Restocking fee", "waived", "Defect claims are refunded in full with no fee.", "WARRANTY", "2")
        amount = gross
    else:
        window = WINDOW_BY_REGION.get(region, WINDOW_DEFAULT_DAYS)
        if days is None:
            add("Delivery date", "blocked", "The order has no delivery date recorded.", "ESCALATION-HANDOFF", "1")
            return result(False, 0, 0, "missing_data",
                          "I cannot start the return window without a delivery date.",
                          needs_review=True, gross=gross)
        if region == "IN":
            window_doc, window_sec = "REGIONAL-EXCEPTIONS", "2"
        elif region == "EU":
            window_doc, window_sec = "REGIONAL-EXCEPTIONS", "1"
        else:
            window_doc, window_sec = "REFUND-POLICY", "3"
        if days > window:
            add("Return window", "blocked",
                "Delivered %d days ago; the window for %s orders is %d days." % (days, region, window),
                window_doc, window_sec)
            return result(False, 0, 0, "outside_window",
                          "The %d day return window for %s has passed." % (window, region), gross=gross)
        add("Return window", "pass",
            "Delivered %d days ago; the window for %s orders is %d days." % (days, region, window),
            window_doc, window_sec)

        if days > FEE_AFTER_DAYS and tier == "enterprise":
            add("Restocking fee", "waived", "Enterprise accounts are exempt from the restocking fee.",
                "ADDENDUM-2026-03-01", "3")
        elif days > FEE_AFTER_DAYS:
            fee = int(round(gross * FEE_PCT / 100.0))
            add("Restocking fee", "applied",
                "%d%% of %d is %d, deducted from the refund." % (FEE_PCT, gross, fee),
                "ADDENDUM-2026-03-01", "2")
            add("Superseded rule", "note",
                "REFUND-POLICY section 5 set 15%; the dated addendum replaced it with 10%.",
                "REFUND-POLICY", "5")
        amount = gross - fee

    # --- caps -----------------------------------------------------------------
    cap = TIER_CAP[tier]
    if amount > ABSOLUTE_CAP and cap > ABSOLUTE_CAP:
        # Two active rules disagree on the ceiling and neither wins on precedence.
        add("Refund limit", "conflict",
            "REFUND-POLICY 7 caps a refund at 25000 whatever the tier, while ACCOUNT-TIER-RULES 3 "
            "allows %d for the %s tier. The amount here is %d." % (cap, tier, amount),
            "REFUND-POLICY", "7")
        add("Tier cap", "conflict",
            "This tier's cap is %d, above the 25000 limit in REFUND-POLICY 7." % cap,
            "ACCOUNT-TIER-RULES", "3")
        add("Precedence", "escalate",
            "Neither rule is a regional exception or a dated addendum, so the agent must not choose.",
            "POLICY-PRECEDENCE", "4")
        return result(False, amount, fee, "cap_conflict",
                      "Two documents disagree about the maximum refund for this order.",
                      needs_review=True, gross=gross)

    if amount > cap:
        add("Tier cap", "capped", "Capped at the %s tier limit of %d." % (tier, cap),
            "ACCOUNT-TIER-RULES", "3")
        amount = cap
    elif amount > ABSOLUTE_CAP:
        add("Refund limit", "capped", "Capped at the absolute limit of %d." % ABSOLUTE_CAP,
            "REFUND-POLICY", "7")
        amount = ABSOLUTE_CAP
    else:
        add("Refund limit", "pass", "%d is inside the %d limit for %s." % (amount, cap, tier),
            "ACCOUNT-TIER-RULES", "3")

    # --- fraud review ---------------------------------------------------------
    if amount > FRAUD_AMOUNT:
        add("Fraud review", "review",
            "%d is above the %d threshold, so a human must review it." % (amount, FRAUD_AMOUNT),
            "FRAUD-ESCALATION", "1")
        return result(False, amount, fee, "fraud_review",
                      "Refunds above %d need a fraud review." % FRAUD_AMOUNT,
                      needs_review=True, gross=gross)
    if refunds_last_30d >= FRAUD_REFUNDS_IN_30D:
        add("Fraud review", "review",
            "This account has had %d refunds in 30 days." % refunds_last_30d, "FRAUD-ESCALATION", "2")
        return result(False, amount, fee, "fraud_review",
                      "Frequent refunds on this account need a fraud review.",
                      needs_review=True, gross=gross)

    return result(True, amount, fee, "ok", "The refund is inside every rule that applies.", gross=gross)
