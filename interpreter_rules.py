"""Wording, without a model.

Two jobs:
  * the fallback when GEMINI_API_KEY is missing or the model call fails, so the app is never dead
    on arrival
  * the sentences the agent uses to finish a turn the model dropped halfway

It reads the same tool results as the model and invents nothing: every amount in the text below
comes out of policy.py. The plan that decides which tools run lives in agent.py, not here.
"""
import re

ORDER_ID_RE = re.compile(r"ORD-[A-Z0-9-]+", re.I)
REFUND_WORDS = re.compile(r"refund|money back|return|reimburse|cancel|fee|restock|eligib", re.I)
# A question about a rule, rather than a request to act on one order.
POLICY_Q = re.compile(r"eligib|window|policy|policies|fee|cap|limit|warrant|tier|how long|how many days|allowed|permitted|rule|conflict|restock", re.I)
STATUS_WORDS = re.compile(r"status|where is|tracking|delivered|shipped", re.I)


def rupees(amount):
    return "\u20b9%s" % format(int(amount), ",")


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").replace("**", "")).strip()


def _best_sentence(body, query, limit=260):
    """The sentence of a policy section that best matches the question, so the answer quotes the document."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", _clean(body)) if s.strip()]
    if not sentences:
        return ""
    terms = set(re.findall(r"[a-z0-9]+", (query or "").lower()))
    best = max(sentences, key=lambda s: len(terms & set(re.findall(r"[a-z0-9]+", s.lower()))))
    return best[:limit]


def policy_answer(text, retrieved):
    """Answer a policy question straight from the retrieved sections, with the citation inline."""
    chunks = retrieved.get("chunks") or []
    if not chunks:
        return "I don't have a document that covers that."
    # Only sections that score close to the best one: the rest are noise that would dilute the answer.
    best = chunks[0]["score"]
    chunks = [c for c in chunks if c["score"] >= 0.8 * best][:2]
    lines = []
    for chunk in chunks:
        sentence = _best_sentence(chunk["text"], text)
        if sentence:
            lines.append("%s [%s]" % (sentence, chunk["label"]))
    if not lines:
        return "I don't have a document that covers that."
    return " ".join(lines)


def _eligibility_from(results):
    for call, result in reversed(results or []):
        if call.get("name") == "check_refund_eligibility":
            return result
    return None


def describe(session, results, text, retrieved):
    """Turn whatever tool results we have into a cited answer."""
    eligibility = _eligibility_from(results)

    if eligibility is not None:
        order_id = eligibility.get("order_id", "")
        if not eligibility.get("ok"):
            return "I could not look that order up. %s" % eligibility.get("detail", "")

        head = "Order %s" % order_id
        code = eligibility["reason_code"]
        if code == "ok":
            lines = ["%s: refund of %s prepared." % (head, rupees(eligibility["amount"]))]
        elif code in ("already_refunded", "outside_window", "not_found", "missing_data"):
            lines = ["%s: no refund. %s" % (head, eligibility["explanation"])]
        else:
            lines = ["%s: escalated to a human reviewer. %s" % (head, eligibility["explanation"])]

        cited = 0
        for check in eligibility.get("checks", []):
            citation = check.get("citation")
            if not citation or cited >= 4:
                continue
            lines.append("%s [%s]" % (_clean(check["detail"]), citation["label"]))
            cited += 1

        if code == "ok":
            lines.append("Nothing is refunded until a human approves it.")
        return " ".join(lines)

    lookup = None
    for call, result in reversed(results or []):
        if call.get("name") == "lookup_order":
            lookup = result
            break

    if lookup is not None:
        if not lookup.get("ok"):
            return ("I could not find order %s. %s"
                    % (ORDER_ID_RE.findall(text)[0] if ORDER_ID_RE.findall(text) else "",
                       lookup.get("detail", "")))
        order = lookup["order"]
        account = lookup["account"]
        parts = ["%s is a %s from %s, %s, for %s (%s)." % (
            order["id"], order["item"], account["name"], account["tier"],
            rupees(order["amount"]), order["status"].replace("_", " "))]
        if order.get("delivered_at"):
            parts.append("Delivered %s." % order["delivered_at"])
        if lookup.get("prior_refunds"):
            parts.append("It already has a refund [REFUND-POLICY \u00a78].")
        return " ".join(parts)

    if retrieved and retrieved.get("chunks"):
        return policy_answer(text, retrieved)
    return "I don't have a document that covers that."
