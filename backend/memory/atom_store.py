"""L1 atoms: SQLite is authoritative; Chroma and FTS5 are retrieval indexes."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


def tokenize(text: str) -> list[str]:
    # Split Han characters so FTS5 can match substrings of Chinese facts.
    return re.findall(r"[\u4e00-\u9fff]|[a-z0-9_]+", text.lower())


class AtomStore:
    def __init__(self, directory: Path, *, semantic: bool = True):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "atoms.sqlite3"
        self.semantic = semantic
        self._collection = None
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS atoms (
                    id TEXT PRIMARY KEY, slot TEXT NOT NULL UNIQUE,
                    content TEXT NOT NULL, source TEXT NOT NULL,
                    updated_at TEXT NOT NULL, vector_dirty INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS atom_revisions (
                    id INTEGER PRIMARY KEY, atom_id TEXT NOT NULL,
                    content TEXT NOT NULL, source TEXT NOT NULL, replaced_at TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS atom_fts USING fts5(
                    atom_id UNINDEXED, content, tokenize='unicode61'
                );
            """)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _vectors(self):
        if self._collection is None:
            import chromadb
            from chromadb.config import Settings
            client = chromadb.PersistentClient(
                path=str(self.directory / "chroma"),
                settings=Settings(anonymized_telemetry=False),
            )
            # Explicit embeddings reuse NAVI's configured embedding endpoint.
            self._collection = client.get_or_create_collection(
                "navi_atoms", embedding_function=None, metadata={"hnsw:space": "cosine"},
            )
        return self._collection

    def remember(self, slot: str, content: str, source: str = "conversation") -> dict:
        slot, content = slot.strip(), content.strip()
        if not slot or not content:
            raise ValueError("A stable semantic slot and non-empty fact are required")
        atom_id = hashlib.sha256(slot.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM atoms WHERE slot=?", (slot,)).fetchone()
            if old and old["content"] == content:
                return dict(old)
            if old:
                conn.execute("INSERT INTO atom_revisions(atom_id,content,source,replaced_at) VALUES(?,?,?,?)",
                             (atom_id, old["content"], old["source"], now))
            conn.execute("""INSERT INTO atoms(id,slot,content,source,updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(slot) DO UPDATE SET content=excluded.content,
                source=excluded.source, updated_at=excluded.updated_at, vector_dirty=1""",
                         (atom_id, slot, content, source, now))
            conn.execute("DELETE FROM atom_fts WHERE atom_id=?", (atom_id,))
            conn.execute("INSERT INTO atom_fts VALUES(?,?)", (atom_id, " ".join(tokenize(content))))
        return {"id": atom_id, "slot": slot, "content": content, "source": source, "updated_at": now}

    def slots(self, limit: int = 128) -> list[str]:
        with self._connect() as conn:
            return [row[0] for row in conn.execute("SELECT slot FROM atoms ORDER BY slot LIMIT ?", (limit,))]

    def search(self, query: str, limit: int = 5) -> list[dict]:
        tokens = list(dict.fromkeys(tokenize(query)))[:64]
        if not tokens or limit <= 0:
            return []
        scores: dict[str, float] = {}
        match = " OR ".join('"' + t + '"' for t in tokens)
        with self._connect() as conn:
            keyword_ids = [row[0] for row in conn.execute(
                "SELECT atom_id FROM atom_fts WHERE atom_fts MATCH ? ORDER BY bm25(atom_fts) LIMIT ?",
                (match, limit * 4),
            )]
            for rank, atom_id in enumerate(keyword_ids, 1):
                scores[atom_id] = scores.get(atom_id, 0) + 1 / (60 + rank)
            if self.semantic:
                try:
                    from llm_client import embed
                    vectors = self._vectors()
                    # Retry dirty entries after an embedding outage. Never trust vector documents
                    # on reads: stale vector hits are hydrated from the current SQLite slot.
                    dirty = conn.execute("SELECT * FROM atoms WHERE vector_dirty=1 LIMIT 16").fetchall()
                    for atom in dirty:
                        indexed_content = atom["content"]
                        vectors.upsert(ids=[atom["id"]], documents=[indexed_content],
                                       embeddings=[embed(indexed_content)])
                        conn.execute("UPDATE atoms SET vector_dirty=0 WHERE id=? AND content=?",
                                     (atom["id"], indexed_content))
                    count = vectors.count()
                    if count:
                        hits = vectors.query(query_embeddings=[embed(query)], n_results=min(count, limit * 4))
                        for rank, atom_id in enumerate(hits["ids"][0], 1):
                            scores[atom_id] = scores.get(atom_id, 0) + 1 / (60 + rank)
                except Exception as exc:
                    logger.debug("L1 semantic search unavailable, using BM25: %s", exc)
            result = []
            for atom_id in sorted(scores, key=lambda item: (-scores[item], item)):
                atom = conn.execute("SELECT * FROM atoms WHERE id=?", (atom_id,)).fetchone()
                if atom:
                    result.append({**dict(atom), "score": scores[atom_id]})
                if len(result) == limit:
                    break
            return result
