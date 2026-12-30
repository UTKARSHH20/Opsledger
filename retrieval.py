"""Keyword retrieval over docs/*.md.

One method is enough for this assignment, so it is plain TF-IDF over sections: no vector
store, no embeddings, no extra service to run. A section is the chunk, which is why a
citation can be exact ("REFUND-POLICY §3") instead of "somewhere in the policy docs".

Coverage is the share of the question's weight that the best section actually matches. It is
the gate for "I don't know": below MIN_COVERAGE the agent abstains instead of guessing.
"""
import math
import os
import re
from pathlib import Path

import embeddings
import policy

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


# --------------------------------------------------------------------------- the hybrid path
# search() above is the fallback and it is unchanged. Everything below is additive: it combines the
# keyword score with a vector similarity, then reranks the best candidates, and it degrades to
# search() the moment the vectors are unavailable or the query cannot be embedded.
#
# The mode is chosen once, from OPSLEDGER_RETRIEVAL (hybrid | semantic | tfidf, default hybrid).
MODE = (os.environ.get("OPSLEDGER_RETRIEVAL") or "hybrid").strip().lower()
WEIGHT_KEYWORD = 0.65       # share of the combined score that comes from TF-IDF
WEIGHT_SEMANTIC = 0.35      # and from the section vector
RERANK_POOL = 8             # how many candidates the phrase rerank looks at
RERANK_WEIGHT = 0.2         # share of the final score that comes from phrase overlap
SUPERSEDE_SECTIONS = True   # swap a replaced section for the one that replaced it


def _phrase_overlap(query, text):
    """Share of the question's word pairs that appear in the section, 0..1.

    A signal a bag of words cannot see: "return window" in that order is stronger evidence than the
    same two words far apart, and it is what separates the section that answers the question from
    the section that merely mentions its words.
    """
    words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if w not in STOP]
    pairs = ["%s %s" % pair for pair in zip(words, words[1:])]
    if not pairs:
        return 0.0
    body = " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))
    return sum(1 for pair in pairs if pair in body) / float(len(pairs))


def _keyword_scores(query):
    """Keyword score per section label, plus the coverage and anchors the gate needs."""
    result = search(query, k=len(CHUNKS))
    return {c["label"]: c["score"] for c in result["chunks"]}, result


def _row(chunk, score, keyword=None, semantic=None, rerank=None, superseded=None):
    row = {"doc": chunk["doc"], "section": chunk["section"], "title": chunk["title"],
           "label": chunk["label"], "text": chunk["text"], "score": round(score, 4)}
    if keyword is not None:
        row["keyword_score"] = round(keyword, 4)
    if semantic is not None:
        row["semantic_score"] = round(semantic, 4)
    if rerank is not None:
        row["rerank_score"] = round(rerank, 4)
    if superseded:
        row["superseded"] = superseded
    return row


def search_semantic(query, k=4):
    """Vector similarity only. Raises embeddings.EmbeddingError if the query cannot be embedded."""
    vecs = embeddings.vectors()
    if not vecs:
        raise embeddings.EmbeddingError("no section vectors")
    qvec = embeddings.embed_query(query)
    scored = []
    for chunk in CHUNKS:
        similarity = embeddings.cosine(qvec, vecs.get(chunk["label"]) or [])
        if similarity > 0:
            scored.append((similarity, chunk))
    if not scored:
        raise embeddings.EmbeddingError("no section is similar to this question")
    scored.sort(key=lambda pair: pair[0], reverse=True)
    chunks = [_row(chunk, score, semantic=score) for score, chunk in scored[:k]]
    return {"chunks": chunks, "coverage": round(min(scored[0][0], 1.0), 4),
            "anchors": sorted(set(_tokens(query)) & ANCHORS)}


def search_hybrid(query, k=4, rerank=True):
    """Keyword and vector scores combined, then the best few reranked on phrase overlap.

    coverage and anchors are the keyword ones, on purpose: they are the "I don't know" gate, and
    the gate must not move because the ranking method changed.
    """
    keyword, base = _keyword_scores(query)
    vecs = embeddings.vectors()
    if not vecs:
        raise embeddings.EmbeddingError("no section vectors")
    qvec = embeddings.embed_query(query)

    scored = []
    for chunk in CHUNKS:
        label = chunk["label"]
        kw = keyword.get(label, 0.0)
        semantic = max(0.0, embeddings.cosine(qvec, vecs.get(label) or []))
        scored.append({"chunk": chunk, "keyword": kw, "semantic": semantic,
                       "combined": WEIGHT_KEYWORD * kw + WEIGHT_SEMANTIC * semantic})
    if not scored:
        raise embeddings.EmbeddingError("no sections to score")

    if rerank:
        pool = sorted(scored, key=lambda row: row["combined"], reverse=True)[:RERANK_POOL]
        for row in pool:
            row["rerank"] = ((1.0 - RERANK_WEIGHT) * row["combined"]
                             + RERANK_WEIGHT * _phrase_overlap(query, row["chunk"]["text"]))

    ordered = sorted(scored, key=lambda row: row.get("rerank", row["combined"]), reverse=True)
    chunks = [_row(row["chunk"], row.get("rerank", row["combined"]),
                   keyword=row["keyword"], semantic=row["semantic"], rerank=row.get("rerank"))
              for row in ordered[:k]]
    return {"chunks": chunks, "coverage": base["coverage"], "anchors": base["anchors"]}


def _by_label(label):
    for chunk in CHUNKS:
        if chunk["label"] == label:
            return chunk
    return None


def apply_supersession(result):
    """Swap a section that a dated addendum replaced for the section that replaced it.

    REFUND-POLICY 5 says 15% and still ranks first for a question about the fee, so quoting it
    answers with a figure the addendum replaced. The replacement keeps the position and the score,
    which keeps the citation honest: the answer cites the section that is actually in force.
    """
    if not SUPERSEDE_SECTIONS:
        return result
    chunks = result.get("chunks") or []
    present = {c["label"] for c in chunks}
    kept = []
    for chunk in chunks:
        replacement = policy.replacement_for(chunk["doc"], chunk["section"])
        if not replacement:
            kept.append(chunk)
            continue
        label = "%s \u00a7%s" % replacement
        if label in present:                 # already there: drop the replaced one
            continue
        fresh = _by_label(label)
        if fresh is None:                    # nothing to swap in: leave the evidence alone
            kept.append(chunk)
            continue
        swapped = dict(chunk)
        for key in ("doc", "section", "title", "text", "label"):
            swapped[key] = fresh[key]
        swapped["superseded"] = chunk["label"]
        kept.append(swapped)
        present.add(label)
    result["chunks"] = kept
    return result


def retrieve(query, k=3, mode=None):
    """The one entry point the agent uses.

    Picks the mode, falls back to TF-IDF with the reason recorded when the vectors cannot be used,
    then applies supersession. The result says which method produced it and whether it fell back,
    so the trace can show it and the study can measure it.
    """
    wanted = (mode or MODE or "tfidf").strip().lower()
    result = None
    fallback = False
    reason = ""

    if wanted in ("hybrid", "semantic"):
        try:
            result = search_hybrid(query, k) if wanted == "hybrid" else search_semantic(query, k)
            result["method"] = wanted
        except embeddings.EmbeddingError as exc:
            fallback, reason = True, str(exc)
        except Exception as exc:              # noqa: BLE001 - any failure means use the fallback
            fallback, reason = True, "%s: %s" % (type(exc).__name__, exc)

    if result is None:
        result = search(query, k)
        result["method"] = "tfidf"
        if wanted != "tfidf":
            fallback = True
            reason = reason or "vectors unavailable"

    result["fallback"] = fallback
    result["fallback_reason"] = reason
    result["requested_mode"] = wanted
    return apply_supersession(result)
