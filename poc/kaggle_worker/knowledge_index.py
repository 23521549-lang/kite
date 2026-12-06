"""BM25 search with SQLite FTS5 (part of SQLite: no GPU, no service, no new library).

* ``search`` finds passages in the Knowledge store (the ``knowledge_search`` tool). Its index file,
  ``<state>/knowledge-index.sqlite3`` (0600), follows the documents by itself: before each search it
  re-reads every document whose converted Markdown or metadata changed (an upload, a Docling
  reconversion) and drops the deleted ones, so no writer has to remember to update it. ``rebuild``
  starts it over (``kite knowledge reindex``).
* ``rank`` orders a few short texts against a query in memory (the lessons of a repository).

Queries are free words: each is quoted, so no FTS syntax ever comes from the caller, and a passage
matches when it has any of them, BM25 putting the best first. Diacritics are folded, so "mat khau"
finds "mật khẩu". Nothing here follows what a document says: callers mark the text as data.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Sequence

INDEX_NAME = "knowledge-index.sqlite3"
PASSAGE_CHARS = 1500
MAX_QUERY_WORDS = 64            # distinct words: a task's goal can be long
TOKENIZE = "unicode61 remove_diacritics 2"
_DOC_ID = re.compile(r"[0-9a-f]{32}")


class SearchUnavailable(RuntimeError):
    """This machine's SQLite was built without FTS5."""


def match_query(text: str) -> str:
    """FTS5 MATCH text for free words: each word quoted, any of them may match ("" without words)."""
    words = dict.fromkeys(word.lower() for word in re.findall(r"\w+", text or ""))
    return " OR ".join(f'"{word}"' for word in list(words)[:MAX_QUERY_WORDS])


def passages(markdown: str) -> list[str]:
    """Paragraphs packed into passages of at most PASSAGE_CHARS (a longer paragraph is cut)."""
    parts, current = [], ""
    for paragraph in (p.strip() for p in re.split(r"\n\s*\n", markdown)):
        for start in range(0, len(paragraph), PASSAGE_CHARS):
            piece = paragraph[start:start + PASSAGE_CHARS]
            if current and len(current) + 2 + len(piece) > PASSAGE_CHARS:
                parts.append(current)
                current = ""
            current = f"{current}\n\n{piece}" if current else piece
    return parts + [current] if current else parts


def _fts(conn: sqlite3.Connection, sql: str) -> None:
    try:
        conn.executescript(sql)
    except sqlite3.OperationalError as exc:
        conn.close()
        raise SearchUnavailable(f"SQLite của máy này không có FTS5 nên không tìm được ({exc})") from exc


def rank(texts: Sequence[str], query: str, limit: int) -> list[int]:
    """Indices of ``texts`` sharing a word with ``query``, best first by BM25, at most ``limit``."""
    match = match_query(query)
    if not match or not texts or limit <= 0:
        return []
    conn = sqlite3.connect(":memory:")
    _fts(conn, f"CREATE VIRTUAL TABLE t USING fts5(body, tokenize='{TOKENIZE}')")
    try:
        conn.executemany("INSERT INTO t(rowid, body) VALUES (?, ?)", ((i + 1, text) for i, text in enumerate(texts)))
        return [row[0] - 1 for row in conn.execute("SELECT rowid FROM t WHERE t MATCH ? ORDER BY bm25(t) LIMIT ?",
                                                   (match, limit))]
    finally:
        conn.close()


def _connect(state_dir: Path) -> sqlite3.Connection:
    path = Path(state_dir) / INDEX_NAME
    if not path.exists():                          # the documents are 0600: so is their text in the index
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    elif path.stat().st_mode & 0o077:
        os.chmod(path, 0o600)  # a loose index file (copied in by hand) is tightened on use
    conn = sqlite3.connect(path, timeout=30)
    _fts(conn, f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(doc_id UNINDEXED, part UNINDEXED, body,
                                                               tokenize='{TOKENIZE}');
        CREATE TABLE IF NOT EXISTS docs (doc_id TEXT PRIMARY KEY, sig TEXT, filename TEXT, scope TEXT,
                                         environment_id TEXT);""")
    return conn


def _sync(conn: sqlite3.Connection, state_dir: Path) -> None:
    """Bring the index level with ``<state>/knowledge``: changed documents re-read, deleted ones dropped."""
    root = Path(state_dir) / "knowledge"
    known = dict(conn.execute("SELECT doc_id, sig FROM docs"))
    found: set[str] = set()
    for folder in sorted(root.iterdir()) if root.is_dir() else ():
        if not _DOC_ID.fullmatch(folder.name):
            continue
        markdown, meta_file = folder / "converted.md", folder / "meta.json"
        try:
            text_stat, meta_stat = markdown.stat(), meta_file.stat()
            sig = f"{text_stat.st_mtime_ns}:{text_stat.st_size}:{meta_stat.st_mtime_ns}"
            if known.get(folder.name) != sig:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    raise ValueError("meta.json is not an object")
                # Strict UTF-8: a converted.md that does not decode (binary
                # dropped in by hand) raises UnicodeDecodeError (a
                # ValueError) and is skipped below — dropped from the index
                # instead of indexed as replacement-char garbage.
                text = markdown.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue                                # half-written or broken: not a document (list_documents)
        found.add(folder.name)
        if known.get(folder.name) == sig:
            continue
        with conn:
            conn.execute("DELETE FROM passages WHERE doc_id = ?", (folder.name,))
            conn.execute("INSERT OR REPLACE INTO docs VALUES (?, ?, ?, ?, ?)",
                         (folder.name, sig, meta.get("filename"), meta.get("scope"), meta.get("environment_id")))
            conn.executemany("INSERT INTO passages (doc_id, part, body) VALUES (?, ?, ?)",
                             ((folder.name, n, body) for n, body in enumerate(passages(text), 1)))
    for gone in set(known) - found:
        with conn:
            conn.execute("DELETE FROM passages WHERE doc_id = ?", (gone,))
            conn.execute("DELETE FROM docs WHERE doc_id = ?", (gone,))


def search(state_dir: Path, query: str, *, scope: str | None = None, environment_id: str | None = None,
           limit: int = 5) -> list[dict]:
    """The passages that best match ``query`` (BM25), each with its document and an excerpt."""
    match = match_query(query)
    if not match:
        return []
    conn = _connect(state_dir)
    try:
        _sync(conn, state_dir)
        rows = conn.execute(
            "SELECT passages.doc_id, docs.filename, docs.scope, docs.environment_id, part, bm25(passages), "
            "snippet(passages, 2, '«', '»', '…', 40) FROM passages JOIN docs ON docs.doc_id = passages.doc_id "
            "WHERE passages MATCH ? AND (? IS NULL OR docs.scope = ?) AND (? IS NULL OR docs.environment_id = ?) "
            "ORDER BY bm25(passages) LIMIT ?",
            (match, scope, scope, environment_id, environment_id, limit)).fetchall()
    finally:
        conn.close()
    return [{"doc_id": doc_id, "filename": filename, "scope": doc_scope, "environment_id": env,
             "passage": part, "score": round(-score, 3), "excerpt": excerpt}
            for doc_id, filename, doc_scope, env, part, score, excerpt in rows]


def rebuild(state_dir: Path) -> dict:
    """Start the index over from the documents on disk."""
    (Path(state_dir) / INDEX_NAME).unlink(missing_ok=True)
    conn = _connect(state_dir)
    try:
        _sync(conn, state_dir)
        documents = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
        count = conn.execute("SELECT count(*) FROM passages").fetchone()[0]
    finally:
        conn.close()
    return {"documents": documents, "passages": count, "index": str(Path(state_dir) / INDEX_NAME)}
