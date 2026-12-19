"""Load tenant-partitioned markdown documents and split them into heading-aware chunks."""

from __future__ import annotations

import re
from pathlib import Path

from app.domain import DOC_ID_RE, TENANT_RE, Chunk, Document

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
MAX_CHUNK_CHARS = 1200


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "section"


def load_corpus(kb_dir: Path, tenants: list[str]) -> list[Document]:
    """Read ``<kb_dir>/<tenant>/*.md``. Tenant and document ids are validated so a crafted
    file name can never escape its tenant partition or break a ``kb://`` URI."""
    docs: list[Document] = []
    for tenant in tenants:
        if not TENANT_RE.match(tenant):
            raise ValueError(f"invalid tenant id: {tenant!r}")
        tenant_dir = kb_dir / tenant
        if not tenant_dir.is_dir():
            continue
        for path in sorted(tenant_dir.glob("*.md")):
            doc_id = path.stem.lower()
            if not DOC_ID_RE.match(doc_id):
                continue
            text = path.read_text(encoding="utf-8")
            docs.append(
                Document(tenant=tenant, doc_id=doc_id, title=_title(text, doc_id), text=text, path=str(path))
            )
    return docs


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m and len(m.group(1)) == 1:
            return m.group(2).strip()
    return fallback


def chunk_document(doc: Document) -> list[Chunk]:
    """Split on headings; long sections are split further on paragraph boundaries.
    Each chunk keeps its section heading so citations can point at ``kb://docs/<id>#<anchor>``."""
    sections: list[tuple[str, list[str]]] = [(doc.title, [])]
    for line in doc.text.splitlines():
        m = _HEADING.match(line)
        if m:
            sections.append((m.group(2).strip(), []))
        else:
            sections[-1][1].append(line)

    chunks: list[Chunk] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for part_no, part in enumerate(_split_long(body)):
            anchor = slugify(heading)
            chunks.append(
                Chunk(
                    chunk_id=f"{doc.tenant}/{doc.doc_id}/{len(chunks)}",
                    tenant=doc.tenant,
                    doc_id=doc.doc_id,
                    title=doc.title,
                    section=heading if part_no == 0 else f"{heading} (cont.)",
                    text=part,
                    anchor=anchor,
                )
            )
    return chunks


def _split_long(body: str) -> list[str]:
    if len(body) <= MAX_CHUNK_CHARS:
        return [body]
    parts: list[str] = []
    current = ""
    for para in re.split(r"\n\s*\n", body):
        if current and len(current) + len(para) > MAX_CHUNK_CHARS:
            parts.append(current.strip())
            current = ""
        current += para + "\n\n"
    if current.strip():
        parts.append(current.strip())
    return parts
