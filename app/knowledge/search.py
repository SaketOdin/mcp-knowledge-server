"""In-memory, tenant-partitioned hybrid search: BM25 (keyword) + cosine (embedding), fused
with Reciprocal Rank Fusion.

Why both: embeddings catch paraphrases ("time off" ~ "annual leave"); BM25 catches exact
identifiers such as error codes or policy numbers that embeddings blur. RRF fuses *ranks*,
so the two score scales never need to be normalised against each other.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from app.domain import Chunk, Document, SearchHit
from app.knowledge.loader import chunk_document
from app.ports import Embedder

_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_STOP = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "my",
        "of",
        "on",
        "or",
        "our",
        "the",
        "to",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
        "we",
        "us",
    }
)


def _stem(tok: str) -> str:
    """Tiny plural folder ("passwords" -> "password", "policies" -> "policy"). Deliberately
    minimal: aggressive stemming hurts exact matching of codes and names."""
    if any(ch.isdigit() for ch in tok) or len(tok) <= 3:
        return tok
    if tok.endswith("ies"):
        return tok[:-3] + "y"
    if tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for raw in _TOKEN.findall(text.lower()):
        if raw in _STOP:
            continue
        tok = _stem(raw)
        out.append(tok)
        if "-" in tok:  # "pay-5021" is also searchable as "pay" and "5021"
            out.extend(p for p in tok.split("-") if p and p not in _STOP)
    return out


@dataclass
class _TenantIndex:
    chunks: list[Chunk] = field(default_factory=list)
    vectors: list[list[float]] = field(default_factory=list)
    term_freqs: list[Counter[str]] = field(default_factory=list)
    lengths: list[int] = field(default_factory=list)
    doc_freq: Counter[str] = field(default_factory=Counter)
    docs: dict[str, Document] = field(default_factory=dict)

    @property
    def avg_len(self) -> float:
        return (sum(self.lengths) / len(self.lengths)) if self.lengths else 1.0


class MemoryKnowledgeIndex:
    """Implements the ``KnowledgeIndex`` port. Each tenant has its own physically separate
    index object, so a query can only ever score that tenant's chunks."""

    BM25_K1 = 1.5
    BM25_B = 0.75

    def __init__(self, embedder: Embedder, rrf_k: int = 60, candidates: int = 30) -> None:
        self._embedder = embedder
        self._rrf_k = rrf_k
        self._candidates = candidates
        self._tenants: dict[str, _TenantIndex] = defaultdict(_TenantIndex)

    async def add_documents(self, docs: list[Document]) -> int:
        added = 0
        for doc in docs:
            idx = self._tenants[doc.tenant]
            idx.docs[doc.doc_id] = doc
            chunks = chunk_document(doc)
            # Title + section are indexed with the body so headings are searchable.
            texts = [f"{c.title}. {c.section}. {c.text}" for c in chunks]
            vectors = await self._embedder.embed_documents(texts)
            for chunk, text, vec in zip(chunks, texts, vectors, strict=True):
                tf = Counter(tokenize(text))
                idx.chunks.append(chunk)
                idx.vectors.append(vec)
                idx.term_freqs.append(tf)
                idx.lengths.append(sum(tf.values()))
                idx.doc_freq.update(tf.keys())
                added += 1
        return added

    def get(self, tenant: str, doc_id: str) -> Document | None:
        idx = self._tenants.get(tenant)
        return idx.docs.get(doc_id) if idx else None

    def list_documents(self, tenant: str) -> list[Document]:
        idx = self._tenants.get(tenant)
        return sorted(idx.docs.values(), key=lambda d: d.doc_id) if idx else []

    def _bm25(self, idx: _TenantIndex, query: str) -> list[tuple[int, float]]:
        terms = tokenize(query)
        n = len(idx.chunks)
        scores: list[tuple[int, float]] = []
        for i, tf in enumerate(idx.term_freqs):
            s = 0.0
            for t in terms:
                f = tf.get(t, 0)
                if not f:
                    continue
                df = idx.doc_freq[t]
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                denom = f + self.BM25_K1 * (1 - self.BM25_B + self.BM25_B * idx.lengths[i] / idx.avg_len)
                s += idf * f * (self.BM25_K1 + 1) / denom
            if s > 0:
                scores.append((i, s))
        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[: self._candidates]

    async def _vector(self, idx: _TenantIndex, query: str) -> list[tuple[int, float]]:
        q = await self._embedder.embed_query(query)
        scores = [(i, sum(a * b for a, b in zip(q, v, strict=True))) for i, v in enumerate(idx.vectors)]
        scores = [s for s in scores if s[1] > 0]
        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[: self._candidates]

    async def search(self, tenant: str, query: str, k: int) -> list[SearchHit]:
        idx = self._tenants.get(tenant)
        if idx is None or not idx.chunks:
            return []
        keyword = self._bm25(idx, query)
        vector = await self._vector(idx, query)
        kw_rank = {i: r for r, (i, _) in enumerate(keyword, start=1)}
        vec_rank = {i: r for r, (i, _) in enumerate(vector, start=1)}
        fused: dict[int, float] = defaultdict(float)
        for ranks in (kw_rank, vec_rank):
            for i, r in ranks.items():
                fused[i] += 1.0 / (self._rrf_k + r)
        ordered = sorted(fused.items(), key=lambda x: x[1], reverse=True)[:k]
        return [
            SearchHit(
                chunk=idx.chunks[i],
                score=round(s, 5),
                keyword_rank=kw_rank.get(i),
                vector_rank=vec_rank.get(i),
            )
            for i, s in ordered
        ]
