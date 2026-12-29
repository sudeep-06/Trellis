"""End-to-end live verification against OpenRouter (requires OPENROUTER_API_KEY).

Usage:
    uv run python scripts/verify_live.py

Runs ingestion, health, hybrid search, a cited answer and an unsupported-question
refusal, asserting that real OpenRouter models were used (not offline fallbacks).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED = "What is the default per-file upload size limit?"
UNSUPPORTED = "What is the CEO's favorite color and the 2031 revenue forecast?"


def load_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        env_file = ROOT / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("OPENROUTER_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    return key


def run(*args: str) -> str:
    cmd = ["uv", "run", "entsearch", *args]
    print("+", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}):\n{result.stdout}\n{result.stderr}")
    return result.stdout


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print("  ok:", message, flush=True)


def main() -> int:
    if not load_key():
        print("OPENROUTER_API_KEY is not set. Add it to .env or export it, then rerun.", file=sys.stderr)
        return 2
    os.environ["OPENROUTER_API_KEY"] = load_key()

    print("1) health (before ingest)")
    health = json.loads(run("health"))
    check(health["provider"] == "openrouter", "active provider is openrouter")
    check(health["generator"].startswith("openrouter:"), f"generator is live: {health['generator']}")
    print(f"  stages: embedder={health['embedder']}, reranker={health['reranker']}")

    print("2) ingest sample corpus")
    ingest_raw = run("ingest", "--path", "data/sample_docs.jsonl", "--recreate")
    summary_line = next(
        line for line in reversed(ingest_raw.splitlines()) if line.startswith("ingest done: ")
    )
    ingest = json.loads(summary_line.removeprefix("ingest done: "))
    check(ingest["chunks"] > 0, f"indexed {ingest['chunks']} chunks from {ingest['documents']} docs")
    check(ingest["embedder"] == health["embedder"], "ingestion used the configured embedder")

    print("3) hybrid search")
    search_out = run("search", "canary rollback", "--mode", "hybrid")
    check("score=" in search_out, "hybrid search returned scored results")

    print("4) cited answer")
    answer = json.loads(run("ask", SUPPORTED, "--json"))
    check(answer["model"].startswith("openrouter:"), f"answer model: {answer['model']}")
    check(bool(answer["citations"]), "answer has citations")
    check(not answer["refused"] and not answer["unverified"], "answer is grounded and verified")
    usage = answer.get("usage") or {}
    check(usage.get("total_tokens", 0) > 0, f"usage recorded: {usage}")

    print("5) refusal on unsupported question")
    refusal = json.loads(run("ask", UNSUPPORTED, "--json"))
    check(bool(refusal["refused"]), "unsupported question refused as required")

    print("\nLive OpenRouter verification passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
