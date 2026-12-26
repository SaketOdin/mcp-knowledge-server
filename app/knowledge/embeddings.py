"""Embedding adapters behind the ``Embedder`` port.

* ``HashingEmbedder`` - deterministic signed feature hashing (unigrams + bigrams). No network
  and no model download, so tests, CI and the offline demo are reproducible.
* ``VoyageEmbedder`` - production embeddings via the Voyage AI REST API. Not exercised in CI
  (needs a key); enable with ``MCPKS_EMBEDDING_PROVIDER=voyage``.
* ``FastEmbedder`` / ``LocalReranker`` - small models that run on your own CPU (the
  ``embeddings`` extra). Downloaded once, on first use; no key, and no text leaves the machine.
* ``CachedEmbedder`` - remembers document vectors on disk, so a restart doesn't embed again.
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import threading
from array import array
from pathlib import Path
from typing import Any

import anyio
import httpx2

from app.ports import Embedder

_TOKEN = re.compile(r"[a-z0-9]+")


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class HashingEmbedder:
    def __init__(self, dim: int = 512) -> None:
        self.dim = dim

    def _embed(self, text: str) -> list[float]:
        tokens = _TOKEN.findall(text.lower())
        features = tokens + [f"{a}_{b}" for a, b in zip(tokens, tokens[1:], strict=False)]
        vec = [0.0] * self.dim
        for feat in features:
            h = int.from_bytes(hashlib.blake2b(feat.encode(), digest_size=8).digest(), "big")
            vec[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        return _normalize(vec)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await anyio.to_thread.run_sync(lambda: [self._embed(t) for t in texts])

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class VoyageEmbedder:
    URL = "https://api.voyageai.com/v1/embeddings"
    BATCH = 128

    def __init__(self, api_key: str, model: str, dim: int = 1024) -> None:
        self.dim = dim
        self._model = model
        self._api_key = api_key

    async def _call(self, texts: list[str], input_type: str) -> list[list[float]]:
        out: list[list[float]] = []
        async with httpx2.AsyncClient(
            timeout=30.0, headers={"Authorization": f"Bearer {self._api_key}"}
        ) as client:
            for i in range(0, len(texts), self.BATCH):
                resp = await client.post(
                    self.URL,
                    json={
                        "model": self._model,
                        "input": texts[i : i + self.BATCH],
                        "input_type": input_type,
                        "output_dimension": self.dim,
                    },
                )
                resp.raise_for_status()
                out.extend(item["embedding"] for item in resp.json()["data"])
        return out

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._call(texts, "document")

    async def embed_query(self, text: str) -> list[float]:
        return (await self._call([text], "query"))[0]


class _LocalModel:
    def __init__(self, name: str) -> None:
        self.name = name
        self._model: Any = None
        self._lock = threading.Lock()

    def _build(self) -> Any:
        raise NotImplementedError

    def model(self) -> Any:
        with self._lock:
            if self._model is None:
                try:
                    self._model = self._build()
                except ImportError as exc:
                    raise RuntimeError("fastembed is not installed: pip install '.[embeddings]'") from exc
        return self._model


class FastEmbedder(_LocalModel):
    dim = 0  # set by the model

    def _build(self) -> Any:
        from fastembed import TextEmbedding

        return TextEmbedding(model_name=self.name)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await anyio.to_thread.run_sync(lambda: [v.tolist() for v in self.model().embed(texts)])

    async def embed_query(self, text: str) -> list[float]:
        vector = await anyio.to_thread.run_sync(lambda: next(iter(self.model().query_embed(text))))
        return [float(x) for x in vector]


class LocalReranker(_LocalModel):
    def _build(self) -> Any:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        return TextCrossEncoder(model_name=self.name)

    async def score(self, query: str, texts: list[str]) -> list[float]:
        scores = await anyio.to_thread.run_sync(lambda: list(self.model().rerank(query, texts)))
        return [1 / (1 + math.exp(-float(s))) for s in scores]  # raw score -> 0..1


class CachedEmbedder:
    """Document vectors in a SQLite file, keyed by model and text. Queries are not stored."""

    def __init__(self, inner: Embedder, model: str, path: Path) -> None:
        self.dim = inner.dim
        self._inner = inner
        self._model = model
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._db.execute("CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, vector BLOB NOT NULL)")

    def _key(self, text: str) -> str:
        return hashlib.sha256(f"{self._model}\n{text}".encode()).hexdigest()

    def _load(self, keys: list[str]) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        with self._lock:
            for key in keys:
                row = self._db.execute("SELECT vector FROM vectors WHERE key = ?", (key,)).fetchone()
                if row:
                    found[key] = array("d", row[0]).tolist()
        return found

    def _save(self, vectors: dict[str, list[float]]) -> None:
        with self._lock, self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO vectors VALUES (?, ?)",
                [(k, array("d", v).tobytes()) for k, v in vectors.items()],
            )

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        keys = [self._key(t) for t in texts]
        known = await anyio.to_thread.run_sync(self._load, keys)
        missing = {k: t for k, t in zip(keys, texts, strict=True) if k not in known}
        if missing:
            vectors = await self._inner.embed_documents(list(missing.values()))
            new = dict(zip(missing, vectors, strict=True))
            await anyio.to_thread.run_sync(self._save, new)
            known |= new
        return [known[k] for k in keys]

    async def embed_query(self, text: str) -> list[float]:
        return await self._inner.embed_query(text)
