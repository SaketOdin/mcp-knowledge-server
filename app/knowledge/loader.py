"""Read tenant-partitioned files and split them into heading-aware chunks.

Every file type becomes markdown: a PDF page, slide or sheet is a ``## Page 3`` section, so
chunking, citations (``kb://docs/<id>#page-3``) and ``get_document`` treat all files alike.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from app.domain import TENANT_RE, Chunk, Document
from app.knowledge.parsers import PARSERS, file_suffix, parse

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
MAX_CHUNK_CHARS = 1200
_MARKDOWN = frozenset({".md", ".markdown"})
_HAS_HEADINGS = _MARKDOWN | {".html", ".htm", ".docx"}
# How to cut text that is too long, best place first: paragraph, line, sentence, word.
_CUTS = ((r"\n\s*\n", "\n\n"), (r"\n", "\n"), (r"(?<=[.!?])\s+", " "), (r"\s+", " "))


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "section"


def document_id(filename: str) -> str:
    """``security-policy.md`` -> ``security-policy``; ``Q3 Plan.pdf`` -> ``q3-plan-pdf``.
    The result always matches ``DOC_ID_RE``, so a crafted file name cannot leave its tenant's
    folder or break a ``kb://`` URI."""
    suffix = file_suffix(filename)
    stem = filename[: -len(suffix)] if suffix else filename
    slug = re.sub(r"[^a-z0-9_]+", "-", stem.lower()).strip("-_")[:100]
    if not stem.isascii():  # letters were lost, so two names could end up the same
        slug = f"{slug}-{hashlib.sha256(stem.encode()).hexdigest()[:8]}".strip("-")
    slug = slug or "document"
    return slug if suffix in _MARKDOWN else f"{slug}-{suffix[1:]}"


def stored_name(filename: str) -> str:
    """The name an upload is saved under: only characters that are safe on every system."""
    suffix = file_suffix(filename)
    doc_id = document_id(filename)
    return (doc_id if suffix in _MARKDOWN else doc_id[: -len(suffix)]) + suffix


def read_file(tenant: str, filename: str, data: bytes, path: str = "") -> Document:
    """Raises ``ValueError`` when the file cannot be read or contains no text."""
    if not TENANT_RE.match(tenant):
        raise ValueError(f"invalid tenant id: {tenant!r}")
    parsed = parse(filename, data)
    suffix = file_suffix(filename)
    parts: list[str] = []
    for section in parsed.sections:
        text = section.text.strip()
        if not text:
            continue
        if suffix not in _HAS_HEADINGS:  # "# 1 priority" on a PDF page is not a heading
            text = re.sub(r"^(#{1,6}\s)", r"\\\1", text, flags=re.MULTILINE)
            if section.location:
                text = f"## {section.location[0].upper()}{section.location[1:]}\n\n{text}"
        parts.append(text)
    if not parts:
        raise ValueError(parsed.warning or "The file contains no text")
    # Markdown is kept exactly as written.
    text = parsed.sections[0].text if suffix in _MARKDOWN else "\n\n".join(parts)
    doc_id = document_id(filename)
    stem = filename[: -len(suffix)]
    fallback = doc_id if suffix in _MARKDOWN else re.sub(r"[-_\s]+", " ", stem).strip() or doc_id
    title = _title(text, fallback) if suffix in _HAS_HEADINGS else fallback
    return Document(
        tenant=tenant, doc_id=doc_id, title=title, text=text, path=path or filename, warning=parsed.warning
    )


def tenant_files(kb_dir: Path, tenant: str) -> list[Path]:
    if not TENANT_RE.match(tenant):
        raise ValueError(f"invalid tenant id: {tenant!r}")
    folder = kb_dir / tenant
    if not folder.is_dir():
        return []
    return sorted(
        p
        for p in folder.iterdir()
        if not p.name.startswith(".") and file_suffix(p.name) in PARSERS and p.is_file()
    )


def load_corpus(kb_dir: Path, tenants: list[str]) -> list[Document]:
    """Read every supported file in ``<kb_dir>/<tenant>/``."""
    return [
        read_file(tenant, path.name, path.read_bytes(), str(path))
        for tenant in tenants
        for path in tenant_files(kb_dir, tenant)
    ]


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m and len(m.group(1)) == 1:
            return m.group(2).strip()
    return fallback


def chunk_document(doc: Document) -> list[Chunk]:
    """Split on headings; long sections are split further, between paragraphs where possible.
    Each chunk keeps its section heading so citations can point at ``kb://docs/<id>#<anchor>``."""
    sections: list[tuple[str, list[str]]] = [(doc.title, [])]
    for line in doc.text.splitlines():
        m = _HEADING.match(line)
        if m:
            sections.append((m.group(2).strip(), []))
        else:
            sections[-1][1].append(line)
    if not any("".join(lines).strip() for _, lines in sections):  # nothing but headings
        sections = [(doc.title, [heading for heading, _ in sections[1:]])]

    chunks: list[Chunk] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for part_no, part in enumerate(_split_long(body)):
            chunks.append(
                Chunk(
                    chunk_id=f"{doc.tenant}/{doc.doc_id}/{len(chunks)}",
                    tenant=doc.tenant,
                    doc_id=doc.doc_id,
                    title=doc.title,
                    section=heading if part_no == 0 else f"{heading} (cont.)",
                    text=part,
                    anchor=slugify(heading),
                )
            )
    return chunks


def _split_long(body: str, cut: int = 0) -> list[str]:
    if len(body) <= MAX_CHUNK_CHARS:
        return [body]
    if cut == len(_CUTS):  # one enormous "word"
        return [body[i : i + MAX_CHUNK_CHARS] for i in range(0, len(body), MAX_CHUNK_CHARS)]
    pattern, glue = _CUTS[cut]
    parts: list[str] = []
    current = ""
    for piece in re.split(pattern, body):
        if current and len(current) + len(piece) > MAX_CHUNK_CHARS:
            parts.append(current.strip())
            current = ""
        if len(piece) > MAX_CHUNK_CHARS:
            parts.extend(_split_long(piece, cut + 1))
        else:
            current += piece + glue
    if current.strip():
        parts.append(current.strip())
    return parts
