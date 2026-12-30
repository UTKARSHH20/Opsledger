"""Section vectors, so retrieval can compare meaning and not only shared words.

Two rules shape this file:

  * the document vectors are computed once, offline, and committed as data/section_embeddings.json
    (scripts/build_embeddings.py writes it). At query time only the question is embedded, so a turn
    costs one small call at most and the app works with no key at all.
  * a question must be embedded by the same provider that built the file. Two embedding spaces have
    no relationship to each other, so mixing them produces similarities that mean nothing. The
    provider is recorded in the file and embed_query() obeys it, even when a key is present.

Providers
  gemini       Gemini's embedding endpoint, through gemini.embed(). Needs a key to build the file.
  local-hash   signed hashed features (words, word pairs, 4-grams), 256 dimensions. No key, no
               network, fully deterministic. It is a stand-in for the Gemini vectors, not a neural
               model: it captures shared word pieces ("restock"/"restocking"), which plain TF-IDF
               does not, and it is what the committed file was built with because there was no key
               available to build it any other way. Rebuild with --provider gemini to replace it.
"""
import hashlib
import json
import math
import re
from pathlib import Path

DIM = 256
LOCAL_MODEL = "signed-hashed-features-256"
GEMINI_DEFAULT_MODEL = "text-embedding-004"

DATA_FILE = Path(__file__).with_name("data") / "section_embeddings.json"

# Kept local so this module has no import cycle with retrieval.py, which imports it.
STOP = set("""a an and are as at be been but by can could do does did for from had has have how
i if in into is it its of on or our so than that the their them then there these they this to
was we were what when where which who why will with would you your about any get got
""".split())


class EmbeddingError(Exception):
    """The vectors cannot be used for this query: no file, a broken file, or a failed call."""


def _words(text):
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 1 and w not in STOP]


def local_embed(text):
    """A deterministic dense vector: signed hashing of words, word pairs and 4-grams.

    Hashing loses the feature names but keeps the geometry, and it needs no model, no download and
    no key. The sign comes from a second bit of the same digest, so colliding features cancel
    instead of piling up.
    """
    vec = [0.0] * DIM
    words = _words(text)
    features = [(w, 1.0) for w in words]
    features += [("%s %s" % pair, 0.5) for pair in zip(words, words[1:])]
    for word in words:
        if len(word) >= 5:
            for i in range(len(word) - 3):
                features.append(("4g:" + word[i:i + 4], 0.35))
    for feature, weight in features:
        digest = hashlib.md5(feature.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[index] += sign * weight
    return _normalise(vec)


def _normalise(vec):
    norm = math.sqrt(sum(v * v for v in vec))
    if not norm:
        return vec
    return [round(v / norm, 6) for v in vec]


def cosine(a, b):
    """Both sides are normalised when they are built, so this is a dot product."""
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


_STATE = {"loaded": False, "data": None, "reason": ""}


def _load():
    if _STATE["loaded"]:
        return _STATE["data"]
    _STATE["loaded"] = True
    try:
        raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not raw.get("vectors"):
            raise ValueError("no vectors in the file")
        _STATE["data"] = raw
    except Exception as exc:                  # noqa: BLE001 - a missing file is a normal state
        _STATE["data"] = None
        _STATE["reason"] = "%s: %s" % (type(exc).__name__, exc)
    return _STATE["data"]


def status():
    data = _load()
    if not data:
        return {"available": False, "provider": None, "model": None, "dim": None,
                "sections": 0, "reason": _STATE["reason"] or "no vector file"}
    return {"available": True, "provider": data.get("provider"), "model": data.get("model"),
            "dim": data.get("dim"), "sections": len(data.get("vectors") or {}),
            "built_at": data.get("built_at"), "reason": ""}


def vectors():
    """label -> vector. Empty when the file is missing or unreadable."""
    return (_load() or {}).get("vectors") or {}


def provider():
    return (_load() or {}).get("provider")


def embed_query(text):
    """The question, in the same space as the committed document vectors. Raises EmbeddingError."""
    data = _load()
    if not data:
        raise EmbeddingError("no section vectors: %s" % (_STATE["reason"] or "file missing"))

    who = data.get("provider")
    if who == "gemini":
        import gemini                          # noqa: PLC0415 - only needed on this path
        vec = gemini.embed(text, data.get("model") or GEMINI_DEFAULT_MODEL)
        if len(vec) != data.get("dim"):
            raise EmbeddingError("query vector is %d dimensions, the file is %d"
                                 % (len(vec), data.get("dim") or 0))
        return _normalise(vec)
    if who == "local-hash":
        return local_embed(text)
    raise EmbeddingError("unknown provider %r in the vector file" % (who,))


def build(chunks, who="local-hash", model=None):
    """The document vectors for a list of section chunks. Used by scripts/build_embeddings.py."""
    if who == "gemini":
        import gemini                          # noqa: PLC0415
        model = model or GEMINI_DEFAULT_MODEL
        out = {}
        for chunk in chunks:
            out[chunk["label"]] = _normalise(gemini.embed(chunk["text"], model))
        return {"provider": "gemini", "model": model, "dim": len(next(iter(out.values()))) if out else 0,
                "vectors": out}
    if who == "local-hash":
        return {"provider": "local-hash", "model": LOCAL_MODEL, "dim": DIM,
                "vectors": {c["label"]: local_embed(c["text"]) for c in chunks}}
    raise ValueError("unknown provider %r" % (who,))
