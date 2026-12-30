"""Keyword retrieval over docs/*.md.

One method is enough for this assignment, so it is plain TF-IDF over sections: no vector
store, no embeddings, no extra service to run. A section is the chunk, which is why a
citation can be exact ("REFUND-POLICY §3") instead of "somewhere in the policy docs".

Coverage is the share of the question's weight that the best section actually matches. It is
the gate for "I don't know": below MIN_COVERAGE the agent abstains instead of guessing.
"""
import math
import re
from pathlib import Path

DOCS_DIR = Path(__file__).with_name("docs")
MIN_COVERAGE = 0.30          # tuned against the eval suite; see README

# A question also has to touch a topic the knowledge base actually covers. Without this a
# question about, say, financing rates scores just above the coverage floor on the strength of
# one shared word, and the agent answers a question no document asked.
ANCHORS = set("""refund refunds return returns window fee fees restocking cap caps limit tier tiers
enterprise plus standard warranty defect defective damaged broken fraud shipment shipping delivery
delayed delay cancel cancellation approval approve escalate escalation policy india eu european
united states order customer_notes""".split())

STOP = set("""a an and are as at be been but by can could do does did for from had has have how
i if in into is it its of on or our so than that the their them then there these they this to
was we were what when where which who why will with would you your about any get got
""".split())

# Words a customer uses mapped to the words the documents use.
SYNONYMS = {
    "money": ["refund"], "back": ["refund"], "return": ["refund", "return"],
    "returns": ["refund", "return"], "reimburse": ["refund"], "reimbursement": ["refund"],
    "late": ["delay", "delayed"], "delay": ["delayed"], "delayed": ["delay"],
    "fee": ["restocking"], "fees": ["restocking"], "restocking": ["fee"],
    "cap": ["limit"], "maximum": ["limit"], "max": ["limit"], "limit": ["cap"],
    "period": ["window"], "deadline": ["window"],
    "broken": ["defective", "defect"], "damaged": ["defective", "defect"],
    "faulty": ["defective", "defect"], "defect": ["defective"],
    "cancel": ["cancelling", "cancel"], "cancellation": ["cancelling", "cancel"],
    "india": ["in"], "eu": ["european", "union"], "europe": ["european"],
    "usa": ["united", "states"], "us": ["united", "states"],
    "approval": ["approved"], "approve": ["approved"],
    "tier": ["tiers"], "enterprise": ["enterprise"], "plus": ["plus"],
    "fraud": ["fraud"], "warranty": ["warranty"], "shipping": ["shipment"],
}


def _tokens(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    out = []
    for w in words:
        if len(w) < 2 or w in STOP:
            continue
        out.append(w)
        out.extend(SYNONYMS.get(w, []))
    return out


def _load():
    chunks = []
    for path in sorted(DOCS_DIR.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        doc_id = re.search(r"\*\*Document ID:\*\*\s*(\S+)", raw)
        title = re.search(r"^#\s+(.+)$", raw, re.M)
        if not doc_id:
            continue
        parts = re.split(r"^##\s+", raw, flags=re.M)
        for part in parts[1:]:
            heading, _, body = part.partition("\n")
            m = re.match(r"(\d+)\.\s*(.+)", heading.strip())
            if not m:
                continue
            section, sec_title = m.group(1), m.group(2).strip()
            text = body.strip()
            terms = {}
            for t in _tokens(title.group(1) if title else "") + _tokens(sec_title) + _tokens(text):
                terms[t] = terms.get(t, 0) + 1
            chunks.append({
                "doc": doc_id.group(1),
                "section": section,
                "title": sec_title,
                "text": text,
                "terms": terms,
                "label": "%s §%s" % (doc_id.group(1), section),
            })
    return chunks


CHUNKS = _load()

# IDF over chunks, so a word that appears everywhere counts for little.
_DF = {}
for _c in CHUNKS:
    for _t in _c["terms"]:
        _DF[_t] = _DF.get(_t, 0) + 1
_N = max(len(CHUNKS), 1)
IDF = {t: math.log((_N + 1.0) / (df + 0.5)) for t, df in _DF.items()}
_UNKNOWN_IDF = math.log((_N + 1.0) / 0.5)


def _idf(term):
    return IDF.get(term, _UNKNOWN_IDF)


def search(query, k=4):
    """Return {"chunks", "coverage", "anchors"}.

    coverage is 0..1: how much of the question's weight the best section matches.
    anchors are the domain words the question touched; an empty list means the knowledge base
    does not cover this topic at all.
    """
    raw = _tokens(query)
    q = list(dict.fromkeys(raw))
    anchors = sorted(set(raw) & ANCHORS)
    if not q:
        return {"chunks": [], "coverage": 0.0, "anchors": []}
    total = sum(_idf(t) for t in q) or 1.0
    scored = []
    for chunk in CHUNKS:
        hit = 0.0
        for t in q:
            if t in chunk["terms"]:
                hit += _idf(t) * (1.0 + 0.5 * min(chunk["terms"][t], 3))
        if hit:
            scored.append((hit / total, chunk))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    top = [{"doc": c["doc"], "section": c["section"], "title": c["title"], "label": c["label"],
            "text": c["text"], "score": round(s, 4)} for s, c in scored[:k]]
    coverage = round(min(scored[0][0], 1.0), 4) if scored else 0.0
    return {"chunks": top, "coverage": coverage, "anchors": anchors}


def sufficient(result):
    """The "I don't know" gate. Both conditions must hold before the agent answers from policy."""
    return bool(result["anchors"]) and result["coverage"] >= MIN_COVERAGE
