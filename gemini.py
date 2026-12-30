"""One REST call path to Gemini. No SDK, no framework: a single POST to generateContent.

GEMINI_MODEL defaults to the rolling Flash alias, so a retired model name cannot break the
deployment. If the API says the model does not exist we try the next known name once and
remember which one worked.
"""
import json
import os

import httpx

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
FALLBACK_MODELS = ["gemini-flash-latest", "gemini-2.5-flash", "gemini-4-neon", "gemini-helium"]
TIMEOUT_SECONDS = 30

_working_model = None
_last_error = None


class GeminiError(Exception):
    pass


def api_key():
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def enabled():
    return bool(api_key())


def last_error():
    return _last_error


def mode():
    """What the app is actually doing: gemini, or the rule fallback because there is no usable key."""
    if not enabled():
        return "rules"
    return "rules" if _last_error else "gemini"


def model_name():
    return _working_model or (os.environ.get("GEMINI_MODEL") or FALLBACK_MODELS[0]).strip()


def _candidates():
    first = model_name()
    return [first] + [m for m in FALLBACK_MODELS if m != first]


def generate(system_prompt, contents, declarations):
    """Return {"text": str, "function_calls": [{"name","args"}]}. Raises GeminiError."""
    global _working_model, _last_error
    if not enabled():
        raise GeminiError("GEMINI_API_KEY is not set")

    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "tools": [{"functionDeclarations": declarations}],
        "generationConfig": {"temperature": 0.2},
    }

    last_error = None
    for model in _candidates():
        try:
            resp = httpx.post(
                ENDPOINT % model,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
                json=body,
                timeout=TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            _last_error = "could not reach Gemini: %s" % exc
            raise GeminiError(_last_error)

        if resp.status_code == 200:
            _working_model = model
            _last_error = None
            return _parse(resp.json())

        _last_error = "%s -> HTTP %s %s" % (model, resp.status_code, resp.text[:180])
        if resp.status_code == 404 or "not found" in resp.text.lower():
            continue          # try the next model name
        raise GeminiError(_last_error)

    raise GeminiError(_last_error or "no model accepted the request")


def _parse(data):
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
            calls.append({"name": fc.get("name"), "args": fc.get("args") or {}})
        elif "text" in part:
            text += part["text"]
    return {"text": text.strip(), "function_calls": calls}
