"""
scripts/ingest_sebi.py

Ingests SEBI investor-education PDFs into embedded_content for the Learning
Agent's RAG retrieval.

For every PDF in data/sebi/:
  1. extract text page by page (pypdf)
  2. split into ~500-800-token chunks with ~100 tokens of overlap
     (chunks may span pages; the page range is recorded)
  3. embed each chunk with gemini-embedding-001 at 1536 dims
     (RETRIEVAL_DOCUMENT, same as all other stored content)
  4. store with source='sebi', title = the document's name, page_number /
     page_end, and a content hash -- chunks whose hash is already stored
     are skipped, so re-running after adding new PDFs only embeds new text.

Title comes from the file name: "SEBI_Investor_Handbook.pdf" is stored and
cited as "SEBI Investor Handbook". Name files the way you want them cited.

Scanned/image-only pages have no extractable text and are reported, not
OCR'd.

Writes to whatever DATABASE_URL points at (.env -- local by default).

Usage (from the project root):
    python -m scripts.ingest_sebi              # ingest
    python -m scripts.ingest_sebi --dry-run    # extract + chunk only; no API calls, no DB writes
    python -m scripts.ingest_sebi --dir path/to/pdfs
"""

import argparse
import re
import sys
from pathlib import Path

from pypdf import PdfReader

from app.rag_store import chunk_pages, estimate_tokens

SOURCE = "sebi"
DEFAULT_DIR = Path(__file__).resolve().parent.parent / "data" / "sebi"


def title_from_filename(path: Path) -> str:
    return re.sub(r"[_\-]+", " ", path.stem).strip()


def extract_pages(path: Path) -> list[tuple[int, str]]:
    reader = PdfReader(str(path))
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        try:
            pages.append((i, page.extract_text() or ""))
        except Exception as exc:  # one bad page shouldn't sink the document
            print(f"    page {i}: text extraction failed ({type(exc).__name__}: {exc})")
            pages.append((i, ""))
    return pages


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="folder of PDFs (default: data/sebi)")
    parser.add_argument("--dry-run", action="store_true", help="extract and chunk only")
    args = parser.parse_args()

    pdfs = sorted(p for p in args.dir.glob("*") if p.suffix.lower() == ".pdf")
    if not pdfs:
        print(f"No PDFs found in {args.dir}")
        return 0

    if not args.dry_run:
        # Imported lazily so --dry-run needs no DB or API keys.
        from sqlalchemy import make_url
        from app.database import engine, DATABASE_URL
        from app.rag_store import ensure_schema, store_chunks
        print(f"Target database host: {make_url(DATABASE_URL).host}")
        with engine.begin() as conn:
            ensure_schema(conn)

    total_inserted = total_skipped = 0
    for pdf in pdfs:
        title = title_from_filename(pdf)
        print(f"{pdf.name}  ->  \"{title}\"")
        try:
            pages = extract_pages(pdf)
        except Exception as exc:
            print(f"    could not read PDF ({type(exc).__name__}: {exc}) -- skipped")
            continue
        empty = [n for n, t in pages if not t.strip()]
        if empty:
            print(f"    {len(empty)}/{len(pages)} pages have no extractable text (scanned?): "
                  f"{empty[:15]}{' ...' if len(empty) > 15 else ''}")
        chunks = chunk_pages(pages)
        sizes = [estimate_tokens(c.content) for c in chunks]
        print(f"    {len(pages)} pages -> {len(chunks)} chunks"
              + (f" (~{min(sizes)}-{max(sizes)} tokens each)" if sizes else ""))

        if args.dry_run:
            for c in chunks[:3]:
                pages_label = c.page_number if c.page_number == c.page_end else f"{c.page_number}-{c.page_end}"
                print(f"      p.{pages_label}: {c.content[:100]}...")
            continue

        # One transaction per PDF: a failure mid-document rolls back only
        # that document, and a re-run picks it up again.
        with engine.begin() as conn:
            inserted, skipped = store_chunks(conn, source=SOURCE, title=title, chunks=chunks, tags=["sebi"])
        total_inserted += inserted
        total_skipped += skipped
        print(f"    embedded {inserted}, skipped {skipped} already-stored")

    if not args.dry_run:
        print(f"Done. {total_inserted} chunks embedded, {total_skipped} duplicates skipped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
