"""
app/rag_store.py

Shared helpers for putting content into embedded_content for the Learning
Agent's RAG retrieval: schema upgrade, chunking, content hashing, batched
Gemini embedding, and inserts. Used by scripts/embed_modules.py and
scripts/ingest_sebi.py so both store chunks identically.

embedded_content.source is the source-type discriminator ('news',
'literacy_content', 'module', 'sebi') -- GET /news filters on it, so new
source types go in the same column rather than a parallel one.
"""

import hashlib
import os
import re
import time
from dataclasses import dataclass

from dotenv import load_dotenv
from google import genai
from google.genai import types
from sqlalchemy import text

load_dotenv()

# Must match app/learning_agent.py's query-side settings, or stored vectors
# and query vectors won't be comparable.
EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSIONS = 1536  # embedded_content.embedding is vector(1536)

# Chunk sizes are in *estimated* tokens. No Gemini tokenizer ships with the
# SDK offline, so we use the usual ~4 characters/token heuristic for English
# prose -- close enough for sizing chunks well inside the model's 2048-token
# input limit.
CHARS_PER_TOKEN = 4
CHUNK_MIN_TOKENS = 500
CHUNK_TARGET_TOKENS = 650
CHUNK_MAX_TOKENS = 800
CHUNK_OVERLAP_TOKENS = 100

EMBED_BATCH_SIZE = 50


# ------------------------------------------------------------------
# Schema
# ------------------------------------------------------------------
def ensure_schema(conn) -> None:
    """
    Idempotently adds the columns citations and dedup need. Safe to run on
    any database (local or Neon) any number of times.
    """
    conn.execute(text("""
        ALTER TABLE embedded_content
            ADD COLUMN IF NOT EXISTS page_number  integer,
            ADD COLUMN IF NOT EXISTS page_end     integer,
            ADD COLUMN IF NOT EXISTS content_hash text
    """))
    conn.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS embedded_content_content_hash_key
            ON embedded_content (content_hash)
    """))


# ------------------------------------------------------------------
# Chunking
# ------------------------------------------------------------------
@dataclass
class Chunk:
    content: str
    page_number: int | None = None  # first page the chunk draws from
    page_end: int | None = None     # last page (same as page_number if one page)


def estimate_tokens(s: str) -> int:
    return max(1, len(s) // CHARS_PER_TOKEN)


def normalize_text(s: str) -> str:
    s = s.replace("­", "")                 # soft hyphens
    s = re.sub(r"(\w)-\n(\w)", r"\1\2", s)      # words hyphenated across lines
    s = re.sub(r"[ \t\f\v\r]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?:;])\s+|\n{2,}|\n(?=[•\-•*]|\d+[.)]\s)")


def _split_units(s: str) -> list[str]:
    """Sentence-ish units; any unit still over the max is hard-split on words."""
    units = []
    for part in _SENTENCE_SPLIT.split(s):
        part = re.sub(r"\s+", " ", part).strip()
        if not part:
            continue
        if estimate_tokens(part) <= CHUNK_MAX_TOKENS:
            units.append(part)
            continue
        words, buf = part.split(" "), []
        for w in words:
            buf.append(w)
            if estimate_tokens(" ".join(buf)) >= CHUNK_TARGET_TOKENS:
                units.append(" ".join(buf))
                buf = []
        if buf:
            units.append(" ".join(buf))
    return units


def chunk_pages(pages: list[tuple[int | None, str]]) -> list[Chunk]:
    """
    pages: [(page_number, page_text), ...] in reading order (page_number is
    None for non-paginated text like module articles).

    Packs sentence units into chunks of ~CHUNK_TARGET_TOKENS (never over
    CHUNK_MAX_TOKENS), carrying ~CHUNK_OVERLAP_TOKENS of trailing sentences
    into the next chunk so an idea split across a boundary is still
    retrievable from either side. Chunks may span pages; page_number /
    page_end record the range.
    """
    units: list[tuple[int | None, str]] = []
    for page_no, page_text in pages:
        for u in _split_units(normalize_text(page_text or "")):
            units.append((page_no, u))
    if not units:
        return []

    def tokens(us):
        return estimate_tokens(" ".join(u for _, u in us))

    def make(us) -> Chunk:
        nums = [p for p, _ in us if p is not None]
        return Chunk(
            content=" ".join(u for _, u in us),
            page_number=min(nums) if nums else None,
            page_end=max(nums) if nums else None,
        )

    chunks: list[Chunk] = []
    current: list[tuple[int | None, str]] = []
    fresh = 0  # units in `current` that aren't overlap carried from the last chunk
    for unit in units:
        if current and tokens(current + [unit]) > CHUNK_MAX_TOKENS:
            chunks.append(make(current))
            overlap: list[tuple[int | None, str]] = []
            for prev in reversed(current):
                if tokens([prev] + overlap) > CHUNK_OVERLAP_TOKENS:
                    break
                overlap.insert(0, prev)
            if tokens(overlap + [unit]) > CHUNK_MAX_TOKENS:
                overlap = []  # a long next sentence leaves no room for overlap
            current, fresh = overlap, 0
        current.append(unit)
        fresh += 1
        if tokens(current) >= CHUNK_TARGET_TOKENS:
            chunks.append(make(current))
            overlap = []
            for prev in reversed(current):
                if tokens([prev] + overlap) > CHUNK_OVERLAP_TOKENS:
                    break
                overlap.insert(0, prev)
            current, fresh = overlap, 0

    if fresh:  # leftover beyond the carried overlap
        tail = make(current)
        if chunks and estimate_tokens(tail.content) < CHUNK_MIN_TOKENS:
            # Too small to stand alone: fold the new sentences into the last
            # chunk if that keeps it under the max, else keep it separate.
            new_units = current[len(current) - fresh:]
            merged = Chunk(
                content=chunks[-1].content + " " + " ".join(u for _, u in new_units),
                page_number=chunks[-1].page_number,
                page_end=max(
                    [p for p in [chunks[-1].page_end] + [p for p, _ in new_units] if p is not None],
                    default=None,
                ),
            )
            if estimate_tokens(merged.content) <= CHUNK_MAX_TOKENS:
                chunks[-1] = merged
            else:
                chunks.append(tail)
        else:
            chunks.append(tail)
    return chunks


def content_hash(content: str) -> str:
    """Hash of whitespace/case-normalized text, so trivial reformatting of
    the same passage still counts as a duplicate."""
    norm = re.sub(r"\s+", " ", content).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------
# Embedding + storage
# ------------------------------------------------------------------
_client = None


def _gemini():
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _client


def embed_documents(contents: list[str]) -> list[list[float]]:
    """Embeds in batches with RETRIEVAL_DOCUMENT, retrying rate limits."""
    vectors: list[list[float]] = []
    for i in range(0, len(contents), EMBED_BATCH_SIZE):
        batch = contents[i:i + EMBED_BATCH_SIZE]
        for attempt in range(5):
            try:
                result = _gemini().models.embed_content(
                    model=EMBEDDING_MODEL,
                    contents=batch,
                    config=types.EmbedContentConfig(
                        task_type="RETRIEVAL_DOCUMENT",
                        output_dimensionality=EMBEDDING_DIMENSIONS,
                    ),
                )
                break
            except Exception as exc:
                if attempt == 4 or "429" not in str(exc) and "RESOURCE_EXHAUSTED" not in str(exc):
                    raise
                wait = 2 ** attempt * 5
                print(f"  rate limited, retrying in {wait}s...")
                time.sleep(wait)
        got = [e.values for e in result.embeddings]
        if len(got) != len(batch) or any(len(v) != EMBEDDING_DIMENSIONS for v in got):
            raise RuntimeError("Unexpected embedding response shape from Gemini")
        vectors.extend(got)
    return vectors


def existing_hashes(conn, hashes: list[str]) -> set[str]:
    if not hashes:
        return set()
    rows = conn.execute(
        text("SELECT content_hash FROM embedded_content WHERE content_hash = ANY(:h)"),
        {"h": hashes},
    ).fetchall()
    return {r[0] for r in rows}


def store_chunks(
    conn,
    *,
    source: str,
    title: str,
    chunks: list[Chunk],
    tags: list[str] | None = None,
    difficulty: str | None = None,
) -> tuple[int, int]:
    """
    Embeds and inserts chunks whose content hash isn't already stored
    anywhere in embedded_content. Returns (inserted, skipped_duplicates).
    """
    seen: set[str] = set()
    todo: list[tuple[Chunk, str]] = []
    hashes = [content_hash(c.content) for c in chunks]
    already = existing_hashes(conn, hashes)
    for c, h in zip(chunks, hashes):
        if h in already or h in seen:
            continue
        seen.add(h)
        todo.append((c, h))

    if todo:
        vectors = embed_documents([c.content for c, _ in todo])
        for (c, h), vec in zip(todo, vectors):
            conn.execute(
                text("""
                    INSERT INTO embedded_content
                        (source, title, content, tags, difficulty, embedding,
                         page_number, page_end, content_hash)
                    VALUES
                        (:source, :title, :content, :tags, COALESCE(:difficulty, 'medium'),
                         CAST(:embedding AS vector), :page_number, :page_end, :content_hash)
                    ON CONFLICT (content_hash) DO NOTHING
                """),
                {
                    "source": source,
                    "title": title,
                    "content": c.content,
                    "tags": tags or [],
                    "difficulty": difficulty,
                    "embedding": "[" + ",".join(str(v) for v in vec) + "]",
                    "page_number": c.page_number,
                    "page_end": c.page_end,
                    "content_hash": h,
                },
            )
    return len(todo), len(chunks) - len(todo)
