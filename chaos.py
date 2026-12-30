"""Chaos Mode: the two fixed test orders from the brief, and the faults that fire on them.

Both faults are counted per session and are deterministic, so a reviewer who reloads sees the
same failure twice and the eval suite can assert on it.
"""

import os

# Order lookup returns a temporary 503 for this order, twice, then works.
LOOKUP_503_ORDER = "ORD-CH-2001"
LOOKUP_FAILURES = 2

# The shipment cancels, then the refund call times out. The retry finishes the job.
# Set OPSLEDGER_CHAOS_REFUND_FAILURES=99 to fail every attempt instead, which is how you watch
# the retries run out and the half finished change get escalated instead of silently dropped.
REFUND_TIMEOUT_ORDER = "ORD-CH-2002"
REFUND_TIMEOUTS = int(os.environ.get("OPSLEDGER_CHAOS_REFUND_FAILURES", "1"))


class TransientError(Exception):
    """A failure the caller may retry. Anything else is a bug, not a blip."""
