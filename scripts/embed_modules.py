"""
scripts/embed_modules.py

Embeds the learning module articles (the learning_modules table that
GET /learning/modules/{name} serves) into embedded_content with
source='module', so /learning/ask can answer from them.

Re-runnable: a module whose chunks are all already stored is skipped. If a
module's article has changed since it was embedded, its old chunks are
replaced so stale text doesn't linger in retrieval.

Writes to whatever DATABASE_URL points at (.env -- local by default).

Usage (from the project root):
    python -m scripts.embed_modules
"""

import sys

from sqlalchemy import text, make_url

from app.database import engine, DATABASE_URL
from app.rag_store import chunk_pages, content_hash, ensure_schema, store_chunks

SOURCE = "module"


def run() -> None:
    print(f"Target database host: {make_url(DATABASE_URL).host}")
    with engine.begin() as conn:
        ensure_schema(conn)
        modules = conn.execute(text("""
            SELECT module_name, article_content, difficulty, tags
            FROM learning_modules ORDER BY module_name
        """)).fetchall()
    if not modules:
        print("No rows in learning_modules -- nothing to embed.")
        return

    total_inserted = 0
    for m in modules:
        chunks = chunk_pages([(None, m.article_content)])
        new_hashes = {content_hash(c.content) for c in chunks}
        # One transaction per module, so a failure part-way through leaves
        # earlier modules committed and this one untouched.
        with engine.begin() as conn:
            stored = {
                r[0] for r in conn.execute(
                    text("SELECT content_hash FROM embedded_content WHERE source = :s AND title = :t"),
                    {"s": SOURCE, "t": m.module_name},
                )
            }
            if stored == new_hashes:
                print(f"skip    {m.module_name} (already embedded, {len(chunks)} chunks)")
                continue
            if stored:
                conn.execute(
                    text("DELETE FROM embedded_content WHERE source = :s AND title = :t"),
                    {"s": SOURCE, "t": m.module_name},
                )
                print(f"replace {m.module_name} (article changed; removed {len(stored)} old chunks)")
            inserted, dupes = store_chunks(
                conn,
                source=SOURCE,
                title=m.module_name,
                chunks=chunks,
                tags=list(m.tags or []),
                difficulty=m.difficulty,
            )
            total_inserted += inserted
            print(f"embed   {m.module_name}: {inserted} chunks"
                  + (f" ({dupes} duplicate chunks skipped)" if dupes else ""))
    print(f"Done. {total_inserted} new chunks embedded.")


if __name__ == "__main__":
    sys.exit(run())
