"""Keeps the search index in step with the files in ``<kb_dir>/<tenant>/``.

The folder is the source of truth. ``refresh`` compares it with what is indexed and re-reads
only what changed, so files can be uploaded, copied in, or synced from git or object storage
while the server runs, and replicas that share the folder see each other's changes.

A tenant's index is replaced in one step after the new one is ready: a search sees either the
old documents or the new ones, never a half-updated mix.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import anyio
import structlog

from app.domain import Document, InvalidInput, NotFound, Unavailable
from app.knowledge.loader import document_id, read_file, stored_name, tenant_files
from app.knowledge.parsers import PARSERS, file_suffix
from app.knowledge.search import IndexedDocument, MemoryKnowledgeIndex

log = structlog.get_logger("library")
Status = Literal["created", "updated", "unchanged"]


@dataclass(frozen=True)
class _File:
    path: Path
    stamp: tuple[int, int]  # modification time and size: cheap to check on every scan
    digest: str
    indexed: IndexedDocument | None  # None: never readable
    problem: str | None = None


@dataclass(frozen=True)
class StoredDocument:
    doc: Document
    filename: str
    updated_at: datetime
    chunks: int


def _stamp(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size


def save_file(kb_dir: Path, tenant: str, filename: str, data: bytes) -> tuple[Path, tuple[int, int]]:
    """Write to a temporary file, then rename: nobody ever reads a half-written document."""
    folder = kb_dir / tenant
    folder.mkdir(parents=True, exist_ok=True)
    doc_id = document_id(filename)
    existing = [p for p in tenant_files(kb_dir, tenant) if document_id(p.name) == doc_id]
    target = existing[0] if existing else folder / stored_name(filename)
    handle, name = tempfile.mkstemp(prefix=".upload-", dir=folder)
    tmp = Path(name)
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.chmod(0o644)
        stamp = _stamp(tmp)
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target, stamp


def delete_files(kb_dir: Path, tenant: str, doc_id: str) -> int:
    """Every file with this id, so deleting one never brings a duplicate back to life."""
    paths = [p for p in tenant_files(kb_dir, tenant) if document_id(p.name) == doc_id]
    for path in paths:
        path.unlink(missing_ok=True)
    return len(paths)


def check_filename(filename: str) -> None:
    if file_suffix(filename) not in PARSERS:
        raise InvalidInput(f"unsupported file type; use one of: {', '.join(sorted(PARSERS))}")
    if len(filename) > 200 or any(c in filename for c in "/\\\x00"):
        raise InvalidInput("the file name must be a plain name of at most 200 characters")


class DocumentLibrary:
    def __init__(
        self, kb_dir: Path, tenants: list[str], index: MemoryKnowledgeIndex, max_chunks: int = 2000
    ) -> None:
        self._kb_dir = kb_dir
        self._index = index
        self._max_chunks = max_chunks
        self._files: dict[str, dict[str, _File]] = {t: {} for t in tenants}
        self._duplicates: dict[str, list[dict[str, str]]] = {t: [] for t in tenants}
        self._locks = {t: anyio.Lock() for t in tenants}

    async def refresh(self) -> int:
        """Index what changed on disk. Returns the number of documents added, changed or removed."""
        return sum([await self._locked(tenant, self._refresh) for tenant in self._files])

    def list_documents(self, tenant: str) -> list[StoredDocument]:
        return [
            StoredDocument(
                doc=f.indexed.doc,
                filename=f.path.name,
                updated_at=datetime.fromtimestamp(f.stamp[0] / 1e9, UTC),
                chunks=len(f.indexed.chunks),
            )
            for _, f in sorted(self._files.get(tenant, {}).items())
            if f.indexed
        ]

    def problems(self, tenant: str) -> list[dict[str, str]]:
        unreadable = [
            {"filename": f.path.name, "problem": f.problem}
            for _, f in sorted(self._files.get(tenant, {}).items())
            if f.problem
        ]
        return unreadable + self._duplicates.get(tenant, [])

    async def put(self, tenant: str, filename: str, data: bytes) -> tuple[StoredDocument, Status]:
        """Add or replace a document. It is parsed and embedded first, so a file that cannot be
        used, or a failing embedding service, leaves the old version in place."""
        check_filename(filename)
        doc_id = document_id(filename)

        async def store(tenant: str) -> Status:
            await self._refresh(tenant)
            files = self._files[tenant]
            old = files.get(doc_id)
            digest = hashlib.sha256(data).hexdigest()
            if old and old.digest == digest and old.indexed and not old.problem:
                return "unchanged"
            name = old.path.name if old else stored_name(filename)
            try:
                indexed = await self._index_file(tenant, name, data)
            except ValueError as exc:
                raise InvalidInput(str(exc)) from exc
            except Exception as exc:
                log.error("document_indexing_failed", tenant=tenant, error=type(exc).__name__)
                raise Unavailable("the document could not be indexed right now; try again") from exc
            try:
                path, stamp = await anyio.to_thread.run_sync(save_file, self._kb_dir, tenant, name, data)
            except OSError as exc:
                log.error("document_save_failed", tenant=tenant, error=str(exc))
                raise Unavailable("the document folder cannot be written to") from exc
            files[doc_id] = _File(path, stamp, digest, indexed)
            self._publish(tenant)
            return "updated" if old else "created"

        status = await self._locked(tenant, store)
        return next(d for d in self.list_documents(tenant) if d.doc.doc_id == doc_id), status

    async def delete(self, tenant: str, doc_id: str) -> None:
        async def remove(tenant: str) -> None:
            await self._refresh(tenant)
            if doc_id not in self._files[tenant]:
                raise NotFound(f"document '{doc_id}' not found")
            try:
                await anyio.to_thread.run_sync(delete_files, self._kb_dir, tenant, doc_id)
            except OSError as exc:
                log.error("document_delete_failed", tenant=tenant, error=str(exc))
                raise Unavailable("the document folder cannot be written to") from exc
            del self._files[tenant][doc_id]
            self._publish(tenant)

        await self._locked(tenant, remove)

    async def _locked[T](self, tenant: str, fn: Callable[[str], Awaitable[T]]) -> T:
        if tenant not in self._locks:
            raise NotFound("unknown tenant")
        async with self._locks[tenant]:
            return await fn(tenant)

    def _publish(self, tenant: str) -> None:
        self._index.replace(tenant, [f.indexed for f in self._files[tenant].values() if f.indexed])

    async def _index_file(self, tenant: str, filename: str, data: bytes, path: str = "") -> IndexedDocument:
        doc = await anyio.to_thread.run_sync(read_file, tenant, filename, data, path)
        return await self._index.prepare(doc, self._max_chunks)

    async def _refresh(self, tenant: str) -> int:
        def scan() -> list[tuple[Path, tuple[int, int]]]:
            if not self._kb_dir.is_dir():  # an unmounted volume must not look like "all deleted"
                raise FileNotFoundError(f"knowledge base folder not found: {self._kb_dir}")
            return [(p, _stamp(p)) for p in tenant_files(self._kb_dir, tenant)]

        old = self._files[tenant]
        new: dict[str, _File] = {}
        changed = 0
        duplicates: list[dict[str, str]] = []
        failure: Exception | None = None
        for path, stamp in await anyio.to_thread.run_sync(scan):
            doc_id = document_id(path.name)
            if doc_id in new:
                used = new[doc_id].path.name
                duplicates.append({"filename": path.name, "problem": f"ignored: same document id as {used}"})
                continue
            before = old.get(doc_id)
            if before and before.path == path and before.stamp == stamp:
                new[doc_id] = before
                continue
            digest = ""
            try:
                data = await anyio.to_thread.run_sync(path.read_bytes)
                digest = hashlib.sha256(data).hexdigest()
                if before and before.digest == digest and before.path == path:
                    new[doc_id] = _File(path, stamp, digest, before.indexed, before.problem)
                    continue
                indexed = await self._index_file(tenant, path.name, data, str(path))
            except ValueError as exc:
                # Perhaps a copy still in progress. Keep answering from the last good version.
                log.warning("document_unreadable", tenant=tenant, file=path.name, problem=str(exc))
                new[doc_id] = _File(path, stamp, digest, before.indexed if before else None, str(exc))
                continue
            except Exception as exc:
                # The disk or the embedding service, not the file: the next scan tries again.
                failure = exc
                if before:
                    new[doc_id] = before
                continue
            new[doc_id] = _File(path, stamp, digest, indexed)
            changed += 1
        changed += len(old.keys() - new.keys())
        if duplicates and duplicates != self._duplicates[tenant]:
            log.warning("duplicate_document_ids", tenant=tenant, files=[d["filename"] for d in duplicates])
        self._duplicates[tenant] = duplicates
        self._files[tenant] = new
        if changed:
            self._publish(tenant)
        if failure:
            raise failure
        return changed
