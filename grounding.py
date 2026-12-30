"""Deterministic grounding checks, run on a reply before anyone sees it.

This is not a second model and not a confidence score. Five checks, each a pure function of the
reply, the evidence the turn actually had, and the numbers the rules engine computed. If any of
them fails, the reply is not shown: the turn escalates instead, with the failed checks named. A
model that says it is grounded changes nothing here.

  citation_exists     every "DOC section" in the reply names a document and section that exist
  citation_supported  every citation is one the turn had (retrieved, or returned by the engine)
  currency_matches    no foreign currency marker in a reply about a rupee order
  amount_consistent   every money figure is one the engine computed, or one the cited sections carry
  claim_supported     a reply that states a money or a day figure carries at least one citation

What these checks cannot do: they cannot tell whether a sentence is a fair reading of a section.
They catch a wrong document, a wrong number, a wrong currency and an uncited claim, which is what a
support reply gets wrong in practice.
"""
import re

import retrieval

# The citation format is the contract with the answer path; this is the same pattern agent.py uses.
CITATION_RE = re.compile(r"([A-Z][A-Z0-9-]{2,})\s*\u00a7\s*(\d+)")
MONEY_RE = re.compile(r"\u20b9\s?([\d,]+)|([\d,]+)\s*INR\b")
DAYS_RE = re.compile(r"\b\d+\s*days?\b", re.I)

SYMBOLS = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac"}
WORDS = {"INR": ("inr", "rupees"), "USD": ("usd", "dollar", "dollars"),
         "EUR": ("eur", "euro", "euros")}

KNOWN = {chunk["label"]: chunk for chunk in retrieval.CHUNKS}


def _cited(reply):
    """Every citation the reply makes, in order, as 'DOC section'."""
    return ["%s \u00a7%s" % (doc, section) for doc, section in CITATION_RE.findall(reply or "")]


def _money(reply):
    """Every money figure in the reply, as an int. A percentage or a day count is not money."""
    values = []
    for rupees, inr in MONEY_RE.findall(reply or ""):
        digits = (rupees or inr).replace(",", "")
        if digits.isdigit():
            values.append(int(digits))
    return values


def _numbers_in(text):
    return {int(match.replace(",", "")) for match in re.findall(r"\d[\d,]*", text or "")
            if match.replace(",", "").isdigit()}


def _figures_in(label):
    """Every number the text of a section contains: caps, thresholds, windows, fees."""
    chunk = KNOWN.get(label)
    return _numbers_in(chunk["text"]) if chunk else set()


# Every figure any policy document carries. A cap or a threshold is not a fabrication, even when the
# sentence quoting it cites the wrong section, so a figure that exists in the corpus is allowed. A
# made-up amount is not in here, which is the case this check exists for.
CORPUS_FIGURES = set()
for _chunk in retrieval.CHUNKS:
    CORPUS_FIGURES |= _numbers_in(_chunk["text"])


def verify(reply, allowed_citations, assessment=None, currency="INR"):
    """Run the five checks. Returns {ok, checks, failures, cited}; never raises on a reply."""
    reply = reply or ""
    allowed = set(allowed_citations or [])
    cited = _cited(reply)
    checks = []

    def record(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    unknown = [label for label in cited if label not in KNOWN]
    record("citation_exists", not unknown,
           "every citation names a real section" if not unknown
           else "no such section: %s" % ", ".join(unknown))

    unsupported = [label for label in cited if label not in allowed]
    record("citation_supported", not unsupported,
           "every citation came from this turn's evidence" if not unsupported
           else "cited but not in the evidence: %s" % ", ".join(unsupported))

    foreign = []
    for code, symbol in SYMBOLS.items():
        if code == currency:
            continue
        if re.search(r"%s\s?\d" % re.escape(symbol), reply):
            foreign.append(symbol)
        for word in WORDS[code]:
            if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(word), reply, re.I):
                foreign.append(word)
    record("currency_matches", not foreign,
           "prices are in %s" % currency if not foreign
           else "a %s order cannot carry %s" % (currency, ", ".join(sorted(set(foreign)))))

    engine = {int(v) for v in ((assessment or {}).get(k) for k in ("amount", "fee", "gross")) if v}
    known = set(engine) | CORPUS_FIGURES
    for label in cited:
        known |= _figures_in(label)
    figures = _money(reply)
    stray = [value for value in figures if value not in known]
    record("amount_consistent", not stray,
           "%d figure(s): the engine's, or a figure a policy document carries" % len(figures)
           if not stray else "figure(s) nothing supports: %s" % ", ".join(str(v) for v in stray))

    states_a_figure = bool(figures) or bool(DAYS_RE.search(reply))
    record("claim_supported", (not states_a_figure) or bool(cited),
           "no figure stated without a source" if states_a_figure and cited
           else ("states a figure with no citation" if states_a_figure
                 else "states no figure, so nothing to support"))

    failures = [check["check"] for check in checks if not check["ok"]]
    return {"ok": not failures, "checks": checks, "failures": failures, "cited": cited}
