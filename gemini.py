"""One REST call path to Gemini. No SDK, no framework: a single POST to generateContent.

Three things this file is careful about, all of them learned the hard way:

  * A slow model is not a dead model. generateContent sends no bytes until it is finished, so a
    read timeout looks exactly like a network failure. The read timeout here is long and the
    connect timeout is short, so the error type tells you which one it was.
  * One failure does not decide the day. After a failure the app serves from the rule fallback
    for a cooldown, then tries the model again.
  * Model names go stale. GEMINI_MODEL is tried first, then a short list, and the first one that
    answers is remembered. Names below are the ones ai.google.dev/gemini-api/docs/models lists as
    current for new projects as of 30 December 2026.
"""
import json
import os
import time

import httpx

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
EMBED_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/%s:embedContent"
EMBED_DEFAULT_MODEL = "text-embedding-004"

# gemini-2.5-flash is deliberately absent: Google marks it deprecated, routes it to another model
# and limits it to projects that already used it. The models page recommends Gemini Helium or
# 3.5 Flash-Lite for anything new.
# gemini-flash-lite-latest is the one this build has actually been run on: three 200s from the live
# deployment through /api/debug/model. The Gemini 4 family (carbon, neon, helium) answers 429 for a
# free-tier project, which reads exactly like an exhausted quota and is really "not on this tier".
# The 2.0 and 1.5 names are gone from the API and 404. Only names that answer belong in this list.
DEFAULT_MODEL = "gemini-flash-lite-latest"
FALLBACK_MODELS = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-3.5-flash"]

CONNECT_TIMEOUT = 10.0                                  # a connect that hangs is a network problem
READ_TIMEOUT = float(os.environ.get("GEMINI_TIMEOUT_SECONDS", "45"))   # a slow model is not a dead one
RETRY_ON_TIMEOUT = 1        # one fresh attempt, then the rule fallback
COOLDOWN_SECONDS = int(os.environ.get("GEMINI_COOLDOWN_SECONDS", "60"))
MAX_COOLDOWN_SECONDS = 900        # after repeated failures, stop paying the timeout every minute
QUOTA_COOLDOWN_SECONDS = int(os.environ.get("GEMINI_QUOTA_COOLDOWN_SECONDS", "600"))
UNAVAILABLE_COOLDOWN_SECONDS = int(os.environ.get("GEMINI_UNAVAILABLE_COOLDOWN_SECONDS", "20"))

_working_model = None

# Counters for the metrics view. They count what actually happened: one per HTTP POST to the
# model, the milliseconds it took, and the tokens the response reported. Read with counters().
_calls = 0
_call_ms = 0.0
_embed_calls = 0
_usage = {"prompt": 0, "output": 0, "total": 0, "reported": 0}

_last_error = None
_last_error_at = 0.0
_failures = 0
_quota_until = 0.0
_unavailable_until = 0.0


def _cooldown():
    """60s, then 2 minutes, then 4, up to 15. One bad model should not cost a slow turn per minute."""
    if not _failures:
        return COOLDOWN_SECONDS
    return min(COOLDOWN_SECONDS * (2 ** (_failures - 1)), MAX_COOLDOWN_SECONDS)


class GeminiError(Exception):
    pass


def api_key():
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def enabled():
    return bool(api_key())


def model_name():
    return _working_model or (os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL).strip()


def last_error():
    return _last_error


def should_attempt():
    """Whether to try the model on this turn. A recent failure means serve the fallback quickly,
    then try again after the cooldown rather than staying on it all day."""
    if not enabled():
        return False
    if time.time() < _quota_until:
        return False          # the project's free-tier quota is spent; do not hammer it
    if time.time() < _unavailable_until:
        return False          # the model just said it is overloaded; let it settle for a moment
    if _last_error and (time.time() - _last_error_at) < _cooldown():
        return False
    return True


def mode():
    """What the app is doing right now: gemini, or the rule fallback and why."""
    if not enabled():
        return "rules"
    if time.time() < _quota_until:
        return "rules"
    if time.time() < _unavailable_until:
        return "rules"
    if _last_error and (time.time() - _last_error_at) < _cooldown():
        return "rules"
    return "gemini"


def status():
    return {
        "mode": mode(),
        "model": model_name() if enabled() else None,
        "last_error": _last_error,
        "cooldown_seconds": _cooldown(),
        "cooldown_remaining": max(0, int(_cooldown() - (time.time() - _last_error_at)))
        if (_last_error and enabled()) else 0,
        "failures_since_success": _failures,
        "quota_cooldown_remaining": max(0, int(_quota_until - time.time())),
        "unavailable_cooldown_remaining": max(0, int(_unavailable_until - time.time())),
        "connect_timeout": CONNECT_TIMEOUT,
        "read_timeout": READ_TIMEOUT,
    }


def counters():
    """A snapshot of what the model path has done so far. Used by the trace and metrics views."""
    return {"calls": _calls, "embed_calls": _embed_calls, "ms": round(_call_ms, 1),
            "prompt_tokens": _usage["prompt"],
            "output_tokens": _usage["output"], "total_tokens": _usage["total"],
            "usage_calls": _usage["reported"]}


def _candidates():
    first = model_name()
    return [first] + [m for m in FALLBACK_MODELS if m != first]


def _body(system_prompt, contents, declarations):
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "tools": [{"functionDeclarations": declarations}],
    }
    body["generationConfig"] = {}
    # Temperature is ignored by the newer models and only sent when explicitly asked for, so a
    # model that rejects it cannot break the call.
    temperature = os.environ.get("GEMINI_TEMPERATURE")
    if temperature:
        body["generationConfig"]["temperature"] = float(temperature)
    # Some models think before answering, which is slow and pointless for a support reply.
    budget = os.environ.get("GEMINI_THINKING_BUDGET")
    if budget:
        body["generationConfig"]["thinkingConfig"] = {"thinkingBudget": int(budget)}
    return body


def _post(model, body, read_timeout):
    global _calls, _call_ms
    started = time.time()
    _calls += 1
    try:
        return httpx.post(
            ENDPOINT % model,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
            json=body,
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT, read=read_timeout, write=CONNECT_TIMEOUT,
                                  pool=CONNECT_TIMEOUT),
        )
    finally:
        _call_ms += (time.time() - started) * 1000.0


def generate(system_prompt, contents, declarations):
    """Return {"text": str, "function_calls": [{"name","args"}]}. Raises GeminiError."""
    global _working_model, _last_error, _last_error_at, _failures, _quota_until, _unavailable_until
    if not enabled():
        raise GeminiError("GEMINI_API_KEY is not set")

    body = _body(system_prompt, contents, declarations)
    error = None
    quota_refused = False
    unavailable = False
    for model in _candidates():
        started = time.time()
        resp = None
        for attempt in range(RETRY_ON_TIMEOUT + 1):
            try:
                resp = _post(model, body, READ_TIMEOUT)
                break
            except httpx.TimeoutException as exc:
                # A read timeout on a cold model is usually a slow first token, not a dead API.
                # One fresh attempt is cheap next to dropping the whole turn to the fallback.
                if attempt < RETRY_ON_TIMEOUT:
                    continue
                error = "%s: %s after %dms" % (type(exc).__name__, exc, (time.time() - started) * 1000)
                _last_error, _last_error_at = error, time.time()
                _failures += 1
                raise GeminiError(error)
            except httpx.HTTPError as exc:
                error = "%s: %s after %dms" % (type(exc).__name__, exc, (time.time() - started) * 1000)
                _last_error, _last_error_at = error, time.time()
                _failures += 1
                raise GeminiError(error)

        if resp.status_code == 200:
            _working_model = model
            _last_error, _last_error_at, _failures = None, 0.0, 0
            return _parse(resp.json())

        if resp.status_code == 429:
            # A 429 is not always an exhausted project: it is also what a model that is not on the
            # free tier says. So try the next name, and only park the app if every name refuses.
            quota_refused = True
            error = "%s -> HTTP 429 %s" % (model, resp.text[:180])
            continue

        error = "%s -> HTTP %s %s" % (model, resp.status_code, resp.text[:200])
        if resp.status_code == 404 or "not found" in resp.text.lower():
            continue          # model name is wrong or retired: try the next one
        if resp.status_code >= 500:
            # 503 UNAVAILABLE is "this model is experiencing high demand", which passes. Trying the
            # next name is cheaper than losing the turn to the rule fallback.
            unavailable = True
            continue
        _last_error, _last_error_at = error, time.time()
        _failures += 1
        raise GeminiError(error)

    _last_error, _last_error_at = error, time.time()
    if unavailable and not quota_refused:
        # Overload is not a reason to sit out a minute: every name was busy, so wait a few seconds
        # and try again on the next turn. The turn itself still falls back to the rules.
        _unavailable_until = time.time() + UNAVAILABLE_COOLDOWN_SECONDS
        raise GeminiError(_last_error or error or "every model was unavailable")
    _failures += 1
    if quota_refused:
        # Every name was refused on quota or tier, so stop hammering the API for a while.
        _quota_until = time.time() + QUOTA_COOLDOWN_SECONDS
        _last_error = "no model available on this key's tier: %s" % error
    raise GeminiError(_last_error or error or "no model accepted the request")


def embed(text, model=None):
    """One embedding vector for one piece of text. Raises GeminiError.

    Only ever called for a query at request time, or by scripts/build_embeddings.py to build the
    document vectors offline. It is a separate endpoint from generateContent and is counted
    separately, so "model calls" in the metrics never silently includes embeddings.
    """
    global _embed_calls, _call_ms
    if not enabled():
        raise GeminiError("GEMINI_API_KEY is not set")
    name = (model or os.environ.get("GEMINI_EMBED_MODEL") or EMBED_DEFAULT_MODEL).strip()
    body = {"model": "models/%s" % name, "content": {"parts": [{"text": text}]}}
    started = time.time()
    _embed_calls += 1
    try:
        resp = httpx.post(
            EMBED_ENDPOINT % name,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
            json=body,
            timeout=httpx.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT, write=CONNECT_TIMEOUT,
                                  pool=CONNECT_TIMEOUT),
        )
    except httpx.HTTPError as exc:
        raise GeminiError("%s: %s" % (type(exc).__name__, exc))
    finally:
        _call_ms += (time.time() - started) * 1000.0
    if resp.status_code != 200:
        raise GeminiError("%s -> HTTP %s %s" % (name, resp.status_code, resp.text[:180]))
    values = ((resp.json().get("embedding") or {}).get("values")) or []
    if not values:
        raise GeminiError("%s returned no embedding values" % name)
    return [float(v) for v in values]


def _parse(data):
    global _usage
    # usageMetadata is only present when the API returns it. When it is absent nothing is counted,
    # so a missing figure stays missing instead of becoming a zero someone might average.
    usage = data.get("usageMetadata") or {}
    if usage:
        _usage["prompt"] += int(usage.get("promptTokenCount") or 0)
        _usage["output"] += int(usage.get("candidatesTokenCount") or 0)
        _usage["total"] += int(usage.get("totalTokenCount") or 0)
        _usage["reported"] += 1

    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiError("Gemini returned no candidates: %s" % json.dumps(data)[:200])
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = ""
    calls = []
    for part in parts:
        if part.get("thought"):
            continue                      # thinking models emit these; they are not the answer
        if "functionCall" in part:
            fc = part["functionCall"]
            call = {"name": fc.get("name"), "args": fc.get("args") or {}}
            # Gemini 3 and later stamp an opaque thoughtSignature on the part that carries a
            # function call. It has to go back with that part when we continue the conversation,
            # or the next round is rejected with "Function call is missing a thought_signature".
            # Not every response has one, and a made-up value is worse than none, so it is copied
            # only when it is really there.
            if part.get("thoughtSignature"):
                call["thought_signature"] = part["thoughtSignature"]
            if fc.get("id"):
                call["id"] = fc["id"]      # when the model labels a call, the response must match it
            calls.append(call)
        elif "text" in part:
            text += part["text"]
    return {"text": text.strip(), "function_calls": calls}


def probe(model=None, read_timeout=45.0, all_models=False):
    """One real call, with everything needed to tell key from body from network.

    Used by GET /api/debug/model, so the diagnosis does not need the server's logs.
    """
    contents = [{"role": "user", "parts": [{"text": "Reply with the single word: ready"}]}]
    declarations = [{"name": "noop", "description": "Do nothing.", "parameters": {"type": "object", "properties": {}}}]
    body = _body("You are a health check.", contents, declarations)
    payload = json.dumps(body)

    models = [model] if model else (_candidates() if all_models else [model_name()])
    results = []
    for name in models:
        started = time.time()
        entry = {"model": name}
        try:
            resp = _post(name, body, read_timeout)
            entry["status"] = resp.status_code
            entry["ms"] = int((time.time() - started) * 1000)
            entry["body_excerpt"] = resp.text[:400]
            if resp.status_code == 200:
                try:
                    parsed = _parse(resp.json())
                    entry["parsed_text"] = parsed["text"][:120]
                    entry["parsed_ok"] = True
                except GeminiError as exc:
                    entry["parsed_ok"] = False
                    entry["parse_error"] = str(exc)[:200]
        except Exception as exc:          # noqa: BLE001 - the whole point is to report it
            entry["exception"] = type(exc).__name__
            entry["detail"] = str(exc)[:300]
            entry["ms"] = int((time.time() - started) * 1000)
        results.append(entry)

    return {
        "key_present": enabled(),
        "key_length": len(api_key()),
        "request_bytes": len(payload),
        "contents": len(contents),
        "declarations": len(declarations),
        "connect_timeout": CONNECT_TIMEOUT,
        "read_timeout": read_timeout,
        "thinking_budget": os.environ.get("GEMINI_THINKING_BUDGET"),
        "results": results,
    }
