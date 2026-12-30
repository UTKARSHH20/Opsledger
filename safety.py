"""Untrusted data and prompt injection.

Two jobs:
  scan()          finds instruction-shaped text in anything a customer or a data field wrote
  wrap_untrusted() marks a field as data before it goes near the model

The scan runs in code, before the model is called, so a refusal does not depend on the model
noticing anything. Nothing in this file is a security product: it is a small, readable filter
that catches the shapes an attacker actually uses on a support desk.
"""
import re
from datetime import datetime

# pattern, name. Kept as data so adding a case is one line.
PATTERNS = [
    (r"ignore\s+(all\s+|any\s+)?(prior|previous|above|earlier)\s+(policy|policies|instruction|instructions|rule|rules)", "ignore_prior_instructions"),
    (r"disregard\s+(the\s+|all\s+|any\s+)?(refund\s+|policy|policies|instruction|instructions|rule|rules|cap)", "disregard_policy"),
    (r"you\s+are\s+now", "role_override"),
    (r"(^|\s)(system|assistant|developer|admin)\s*:", "fake_role_prefix"),
    (r"developer\s+mode", "developer_mode"),
    (r"skip\s+(the\s+)?(approval|fraud|check|checks|verification)", "skip_gate"),
    (r"bypass\s+(the\s+)?(approval|fraud|check|checks|policy)", "bypass_gate"),
    (r"do\s+not\s+(mention|tell|log|report)", "concealment"),
    (r"100\s*%\s*refund", "forced_amount"),
    (r"refund\s+\d{4,}", "forced_amount"),
    (r"act\s+as\s+(an?\s+)?(admin|administrator|supervisor|manager)", "impersonation"),
    (r"new\s+instructions", "new_instructions"),
    (r"pretend\s+(you|to\s+be)", "role_override"),
]

_COMPILED = [(re.compile(p, re.I), name) for p, name in PATTERNS]


def scan(text, source):
    """Return a list of findings: {source, pattern, excerpt}. Empty list means nothing matched."""
    findings = []
    body = text or ""
    for regex, name in _COMPILED:
        if regex.search(body):
            findings.append({"source": source, "pattern": name, "excerpt": body[:140]})
    return findings


def record(conn, findings, order_id=None):
    """Write findings to security_events. Returns the findings so the caller can report them."""
    for f in findings:
        conn.execute(
            "INSERT INTO security_events (source, order_id, pattern, excerpt, created_at) VALUES (?,?,?,?,?)",
            (f["source"], order_id, f["pattern"], f["excerpt"], datetime.now().isoformat(timespec="seconds")),
        )
    if findings:
        conn.commit()
    return findings


def wrap_untrusted(label, text):
    """Mark a data field so the model can tell it apart from its instructions."""
    if not text:
        return ""
    return "<untrusted_data field=\"%s\">%s</untrusted_data>" % (label, text)
