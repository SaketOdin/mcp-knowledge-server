"""Manage a tenant's documents from the command line, without a running server.

    mcpks-docs --tenant acme list
    mcpks-docs --tenant acme add handbook.pdf policies/*.docx
    mcpks-docs --tenant acme delete handbook-pdf

It changes the files in ``<data_dir>/kb/<tenant>/``. A running server notices within
``MCPKS_KB_REFRESH_SECONDS``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.config import Settings
from app.domain import DomainError
from app.knowledge.library import check_filename, delete_files, save_file
from app.knowledge.loader import chunk_document, document_id, read_file, tenant_files


def add(settings: Settings, tenant: str, path: Path) -> str:
    check_filename(path.name)
    data = path.read_bytes()
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"the file is larger than {settings.max_upload_mb} MB")
    doc = read_file(tenant, path.name, data)
    chunks = len(chunk_document(doc))
    if chunks > settings.max_chunks_per_document:
        raise ValueError(
            f"the document has {chunks} passages; the limit is {settings.max_chunks_per_document}"
        )
    save_file(settings.kb_dir, tenant, path.name, data)
    return f"{doc.doc_id} ({chunks} passages)" + (f" - {doc.warning}" if doc.warning else "")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tenant", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("add").add_argument("files", nargs="+", type=Path)
    commands.add_parser("delete").add_argument("doc_id")
    args = parser.parse_args(argv)

    settings = Settings()
    if args.tenant not in settings.tenant_list():
        sys.exit(f"unknown tenant {args.tenant!r}; MCPKS_TENANTS lists {settings.tenants}")
    files = {document_id(p.name): p for p in reversed(tenant_files(settings.kb_dir, args.tenant))}
    if args.command == "list":
        for doc_id, path in sorted(files.items()):
            print(f"{doc_id:<40} {path.name}")
    elif args.command == "delete":
        if not delete_files(settings.kb_dir, args.tenant, args.doc_id):
            sys.exit(f"document {args.doc_id!r} not found")
        print(f"deleted {args.doc_id}")
    else:
        failed = False
        for path in args.files:
            try:
                print(f"added {add(settings, args.tenant, path)}")
            except (OSError, ValueError, DomainError) as exc:
                failed = True
                print(f"{path}: {exc}", file=sys.stderr)
        sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
