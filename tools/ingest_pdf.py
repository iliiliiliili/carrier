#!/usr/bin/env python
"""Ingest a local PDF (or .txt/.md/.tex/.html) into the project's evidence index.

Why a custom tool: the stock `evidence.ingestion.ingest_item` rebuilds the BM25
index over ONLY the newly-ingested chunks, which would clobber the existing
corpus. This tool instead:

  1. extracts + chunks the target file,
  2. upserts the paper + its chunks into the SQLite store,
  3. rebuilds BM25 over the FULL store (all papers), and
  4. attempts the FAISS dense index (best-effort; BM25-only if no embedder).

Usage:
    python tools/ingest_pdf.py <file> [<file> ...]
    python tools/ingest_pdf.py --corpus <dir>     # ingest every supported doc under dir
"""
from __future__ import annotations

import sys
from pathlib import Path

# Make the evidence package importable regardless of which venv runs this.
sys.path.insert(0, "/home/io/code/evidence-mcp/src")

from evidence.config import EvidenceConfig  # noqa: E402
from evidence.facade import AppContext  # noqa: E402
from evidence.ingestion.chunker import chunk_document  # noqa: E402
from evidence.ingestion.pdf import doc_id_for  # noqa: E402
from evidence.ingestion.pipeline import _extract, _rebuild_indexes  # noqa: E402
from evidence.indexes.store import ChunkRecord, PaperRecord  # noqa: E402


def ingest_file(path: Path, app: AppContext) -> dict:
    doc = _extract(path)
    paper_id = doc_id_for(path)
    paper = PaperRecord(
        paper_id=paper_id,
        title=doc.title or path.stem,
        path=str(path),
        source_format=path.suffix.lower() or "bin",
        n_pages=doc.n_pages,
        meta=dict(doc.meta),
    )
    app.store.upsert_paper(paper)

    chunks = []
    if doc.pages and len(doc.pages) > 1:
        for i, page_text in enumerate(doc.pages, start=1):
            if not page_text.strip():
                continue
            chunks.extend(chunk_document(page_text, app.cfg.chunking, page=i))
    else:
        chunks = chunk_document(doc.text, app.cfg.chunking)

    for idx, ch in enumerate(chunks):
        ch.paper_id = paper_id
        ch.chunk_id = f"{paper_id}#c{idx}"
        ch.meta = {
            "heading": ch.heading,
            "section_id": getattr(ch, "section_id", None),
            "section_heading": ch.heading,
            "is_first_in_section": getattr(ch, "is_first_in_section", None),
            "is_last_in_section": getattr(ch, "is_last_in_section", None),
        }
        app.store.upsert_chunk(
            ChunkRecord(
                chunk_id=ch.chunk_id,
                paper_id=paper_id,
                ordinal=idx,
                heading=ch.heading,
                page=ch.page,
                text=ch.text,
                tokens=ch.tokens,
                meta=ch.meta,
            )
        )
    return {"paper_id": paper_id, "title": paper.title, "chunks": len(chunks),
            "n_pages": doc.n_pages, "path": str(path)}


def main(argv: list[str]) -> int:
    cfg = EvidenceConfig.load()  # auto-discovers .evidence/config.yaml from CWD
    app = AppContext(cfg)

    targets: list[Path] = []
    if "--corpus" in argv:
        d = Path(argv[argv.index("--corpus") + 1])
        supported = {".pdf", ".tex", ".ltx", ".latex", ".html", ".htm",
                     ".txt", ".md", ".markdown"}
        targets = sorted(p for p in d.rglob("*")
                         if p.is_file() and p.suffix.lower() in supported)
    else:
        targets = [Path(a) for a in argv if not a.startswith("--")]

    if not targets:
        print(__doc__)
        return 2

    reports = []
    for t in targets:
        if not t.exists():
            print(f"SKIP (missing): {t}")
            continue
        reports.append(ingest_file(t, app))

    # Rebuild indexes over the FULL store so existing chunks are preserved.
    all_ids = app.store.all_chunk_ids()
    all_texts = [app.store.get_chunk(cid).text for cid in all_ids]
    _rebuild_indexes(app.cfg, app.models, app.store, all_ids, all_texts)

    print("\n=== ingest report ===")
    for r in reports:
        print(f"  {r['title']!r}: {r['chunks']} chunks, {r['n_pages']} pages "
              f"-> {r['paper_id']}")
    print(f"\nstore now: {app.store.count_papers()} papers, "
          f"{app.store.count_chunks()} chunks")
    app.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
