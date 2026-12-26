"""How good is search alone when people don't use the documents' own words?

python -m evals.search_eval              # your configured embeddings and reranker
python -m evals.search_eval --compare    # all offline combinations (needs the `embeddings` extra)
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import anyio

from app.config import Settings
from app.container import build_container
from app.security.audit import MemoryAuditSink

ROOT = Path(__file__).resolve().parent.parent


async def measure(settings: Settings) -> tuple[float, float, float]:
    container = build_container(settings, "inproc", audit=MemoryAuditSink())
    await container.library.refresh()
    cases = [json.loads(x) for x in (ROOT / "evals" / "reworded.jsonl").read_text("utf-8").splitlines()]
    ranks = []
    for case in cases:
        hits = await container.index.search("acme", case["question"], 5)
        right = (
            i
            for i, h in enumerate(hits, start=1)
            if h.chunk.doc_id == case["doc"] and case["contains"] in h.chunk.text
        )
        ranks.append(next(right, 0))
    n = len(ranks)
    return (
        sum(r == 1 for r in ranks) / n,
        sum(0 < r <= 3 for r in ranks) / n,
        sum(1 / r for r in ranks if r) / n,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Search quality on reworded questions")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--min-top3", type=float, default=0.0, help="fail below this share")
    args = parser.parse_args()
    configs = [Settings(data_dir=ROOT / "data")]
    if args.compare:
        configs = [
            Settings.model_validate({"data_dir": ROOT / "data", "embedding_provider": e, "reranker": r})
            for e in ("hashing", "fastembed")
            for r in ("none", "local")
        ]
    print(f"{'embeddings':<12}{'reranker':<10}{'first':>7}{'top 3':>7}{'MRR@5':>7}")
    worst = 1.0
    for s in configs:
        first, top3, mrr = anyio.run(measure, s)
        worst = min(worst, top3)
        print(f"{s.embedding_provider:<12}{s.reranker:<10}{first:>7.0%}{top3:>7.0%}{mrr:>7.2f}")
    if worst < args.min_top3:
        raise SystemExit(f"top 3 is below {args.min_top3:.0%}")


if __name__ == "__main__":
    main()
