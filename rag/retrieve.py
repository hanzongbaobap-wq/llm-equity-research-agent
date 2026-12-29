"""Hybrid retrieval: dense (Chroma/bge) + sparse (BM25), fused with RRF."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

import chromadb  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402
from sentence_transformers import SentenceTransformer  # noqa: E402

MODEL_NAME = str(Path(__file__).parent / "data" / "models" / "bge-small-zh-v1.5") if (Path(__file__).parent / "data" / "models" / "bge-small-zh-v1.5").exists() else "BAAI/bge-small-zh-v1.5"
DB_DIR = Path(__file__).parent / "data" / "chroma_db"
COLLECTION = "equity_reports"
_BGE_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

_model: SentenceTransformer | None = None
_col = None
_bm25 = None
_corpus_ids: list[str] = []
_corpus_docs: list[str] = []


def _get():
    global _model, _col, _bm25, _corpus_ids, _corpus_docs
    if _model is None:
        _model = SentenceTransformer(MODEL_NAME)
        client = chromadb.PersistentClient(path=str(DB_DIR))
        _col = client.get_or_create_collection(COLLECTION)
        data = _col.get()
        _corpus_ids = data["ids"]
        _corpus_docs = data["documents"]
        _bm25 = BM25Okapi([list(d) for d in _corpus_docs])  # char-level: CN friendly
    return _model, _col, _bm25


def _tokenize(s: str) -> list[str]:
    return list(s)


def search(query: str, top_k: int = 5, date_from: str | None = None) -> list[dict]:
    """Hybrid search over report chunks. Optional metadata date filter (YYYY-MM-DD)."""
    model, col, bm25 = _get()
    if col.count() == 0:
        return []

    dense = col.query(
        query_embeddings=[model.encode(
            _BGE_QUERY_PREFIX + query, normalize_embeddings=True
        ).tolist()],
        n_results=min(top_k * 4, col.count()),
        where={"date": {"$gte": date_from}} if date_from else None,
    )
    dense_ids, dense_dist = dense["ids"][0], dense["distances"][0]

    bm25_scores = bm25.get_scores(_tokenize(query))
    sparse_rank = sorted(range(len(bm25_scores)), key=lambda i: -bm25_scores[i])[:top_k * 4]
    sparse_ids = [_corpus_ids[i] for i in sparse_rank]

    # Reciprocal Rank Fusion
    K = 60
    scores: dict[str, float] = {}
    for rank, cid in enumerate(dense_ids):
        scores[cid] = scores.get(cid, 0) + 1 / (K + rank + 1)
    for rank, cid in enumerate(sparse_ids):
        if cid in scores or cid in set(_corpus_ids):
            scores[cid] = scores.get(cid, 0) + 1 / (K + rank + 1)
    fused = sorted(scores.items(), key=lambda kv: -kv[1])[:top_k]

    out = []
    for cid, score in fused:
        doc = _corpus_docs[_corpus_ids.index(cid)]
        meta = _col.get(ids=[cid])["metadatas"][0]
        out.append({"id": cid, "score": round(score, 4), "text": doc, "metadata": meta,
                    "dense_hit": cid in set(dense_ids)})
    return out


if __name__ == "__main__":
    import sys
    q = sys.argv[1] if len(sys.argv) > 1 else "最近的大盘结构性行情怎么看"
    for r in search(q, top_k=3):
        print(f"[{r['score']}] {r['metadata']['date']} {r['metadata']['section']} ({r['id']})")
        print(f"    {r['text'][:120]}...")
