"""Chunk grounding sources and retrieve evidence per claim (dependency-free BM25)."""
from __future__ import annotations
import math, re
from collections import Counter
from dataclasses import dataclass
from .loaders import Source

STOP = set("""a an the and or but if of to in on at for with by from as is are was were be been being this that these
those it its we you they i he she our your their my me us them will would can could should shall may might do does did
have has had not no so than then there here what which who whom when where why how all any each also just about into
over please thanks thank hi hello dear regards best""".split())

def tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9][a-z0-9.%$/-]*", s.lower()) if t not in STOP]

@dataclass
class Chunk:
    chunk_id: str      # e.g. DOC1#3
    source: Source
    text: str

def chunk_sources(sources: list[Source], max_words: int = 160, overlap: int = 30) -> list[Chunk]:
    chunks: list[Chunk] = []
    for s in sources:
        # keep line structure (speaker turns, chat lines) by packing whole lines
        lines, buf, n, idx = s.text.splitlines(), [], 0, 1
        for line in lines:
            w = len(line.split())
            if buf and n + w > max_words:
                chunks.append(Chunk(f"{s.source_id}#{idx}", s, "\n".join(buf)))
                idx += 1
                tail = " ".join(" ".join(buf).split()[-overlap:])
                buf, n = [tail], len(tail.split())
            buf.append(line); n += w
        if any(x.strip() for x in buf):
            chunks.append(Chunk(f"{s.source_id}#{idx}", s, "\n".join(buf)))
    return chunks

class BM25:
    def __init__(self, chunks: list[Chunk], k1=1.5, b=0.75):
        self.chunks, self.k1, self.b = chunks, k1, b
        self.docs = [Counter(tokens(c.text)) for c in chunks]
        self.lens = [sum(d.values()) for d in self.docs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 1
        df = Counter(t for d in self.docs for t in d)
        N = len(chunks)
        self.idf = {t: math.log(1 + (N - n + 0.5) / (n + 0.5)) for t, n in df.items()}

    def search(self, query: str, k: int = 4) -> list[tuple[Chunk, float]]:
        q = tokens(query)
        scored = []
        for c, d, L in zip(self.chunks, self.docs, self.lens):
            s = 0.0
            for t in q:
                if t in d:
                    f = d[t]
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * L / self.avg))
            if s > 0:
                scored.append((c, s))
        scored.sort(key=lambda x: -x[1])
        return scored[:k]

# ---------- hybrid retrieval: keyword (BM25) + meaning (embeddings) ----------
import hashlib, json
from pathlib import Path

class EmbeddingCache:
    """Embeddings are cached on disk so a large mailbox is embedded once, not on every run."""
    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.data: dict[str, list[float]] = {}
        if self.path and self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    k, v = json.loads(line); self.data[k] = v
    def key(self, model: str, text: str) -> str:
        return hashlib.sha256(f"{model}\n{text}".encode()).hexdigest()
    def add(self, items: dict[str, list[float]]):
        self.data.update(items)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                for k, v in items.items():
                    f.write(json.dumps([k, v]) + "\n")

def _cos(a, b):
    num = sum(x * y for x, y in zip(a, b))
    da = math.sqrt(sum(x * x for x in a)); db = math.sqrt(sum(y * y for y in b))
    return num / (da * db) if da and db else 0.0

class HybridIndex:
    """Reciprocal-rank fusion of BM25 and embedding similarity. Finds evidence that says the same thing in
    different words ("launch is locked in" vs "go-live confirmed"), which keyword search alone misses."""
    def __init__(self, chunks: list[Chunk], embedder=None, cache: EmbeddingCache | None = None, batch: int = 64):
        self.chunks, self.bm25, self.embedder = chunks, BM25(chunks), embedder
        self.vecs = None
        if embedder is not None:
            cache = cache or EmbeddingCache(None)
            keys = [cache.key(embedder.embed_model, c.text) for c in chunks]
            todo = [(k, c.text) for k, c in zip(keys, chunks) if k not in cache.data]
            for i in range(0, len(todo), batch):
                part = todo[i:i + batch]
                vecs = embedder.embed([t for _, t in part])
                cache.add({k: v for (k, _), v in zip(part, vecs)})
            self.vecs = [cache.data[k] for k in keys]

    def search(self, query: str, k: int = 4, rrf_k: int = 60) -> list[tuple[Chunk, float]]:
        pool = max(k * 5, 20)
        kw = self.bm25.search(query, pool)
        if self.vecs is None:
            return kw[:k]
        qv = self.embedder.embed([query])[0]
        sem = sorted(((c, _cos(qv, v)) for c, v in zip(self.chunks, self.vecs)), key=lambda x: -x[1])[:pool]
        score: dict[str, float] = {}
        by = {}
        for ranked in (kw, sem):
            for r, (c, _) in enumerate(ranked):
                score[c.chunk_id] = score.get(c.chunk_id, 0) + 1 / (rrf_k + r + 1)
                by[c.chunk_id] = c
        best = sorted(score.items(), key=lambda x: -x[1])[:k]
        return [(by[i], s) for i, s in best]
