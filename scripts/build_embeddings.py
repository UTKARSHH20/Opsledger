"""Write data/section_embeddings.json, the precomputed vectors for every policy section.

    python scripts/build_embeddings.py                     # local vectors, no key, no network
    python scripts/build_embeddings.py --provider gemini    # Gemini's embedding model, needs a key
    python scripts/build_embeddings.py --probe              # which embedding model names answer

The file is committed so that the app and the retrieval study both work with no key and no quota,
and a turn only ever embeds the question. Rebuilding is the only thing that touches the document
side, and it changes nothing else: retrieval reads the file, it does not care who wrote it.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embeddings      # noqa: E402
import gemini          # noqa: E402
import retrieval       # noqa: E402

# Names to try with --probe. They are unverified here: there was no key to test them with, and a
# model list goes stale, so the probe asks the API instead of trusting this list.
PROBE_MODELS = ["text-embedding-004", "gemini-embedding-001", "text-multilingual-embedding-002"]


def probe():
    print("key present: %s" % gemini.enabled())
    for name in PROBE_MODELS:
        started = time.time()
        try:
            vec = gemini.embed("refund window in india", name)
            print("  %-34s ok, %d dimensions, %dms" % (name, len(vec), int((time.time() - started) * 1000)))
        except Exception as exc:              # noqa: BLE001 - the point is to report it
            print("  %-34s %s: %s" % (name, type(exc).__name__, str(exc)[:140]))


def main():
    parser = argparse.ArgumentParser(description="Build the section vectors.")
    parser.add_argument("--provider", default="local-hash", choices=["local-hash", "gemini"])
    parser.add_argument("--model", default=None, help="embedding model name, for --provider gemini")
    parser.add_argument("--probe", action="store_true", help="test which embedding model names answer")
    args = parser.parse_args()

    if args.probe:
        probe()
        return 0

    started = time.time()
    built = embeddings.build(retrieval.CHUNKS, args.provider, args.model)
    payload = {
        "provider": built["provider"],
        "model": built["model"],
        "dim": built["dim"],
        "sections": len(built["vectors"]),
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "seconds": round(time.time() - started, 2),
        "vectors": built["vectors"],
    }
    embeddings.DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    embeddings.DATA_FILE.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    print("wrote %s: %d sections, %d dimensions, provider %s (%s), %.2fs"
          % (embeddings.DATA_FILE, payload["sections"], payload["dim"], payload["provider"],
             payload["model"], payload["seconds"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
