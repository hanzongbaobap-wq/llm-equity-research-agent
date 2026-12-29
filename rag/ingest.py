"""Ingest pipeline: source markdown -> chunks -> embeddings -> Chroma.

Usage:
    python ingest.py            # sync reports from DSA + embed + upsert
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")  # CN-friendly model download

import chromadb  # noqa: E402
from sentence_transformers import SentenceTransformer  # noqa: E402

from chunking import parse_dir  # noqa: E402

HERE = Path(__file__).parent
MODEL_NAME = str(HERE / "data" / "models" / "bge-small-zh-v1.5") if (HERE / "data" / "models" / "bge-small-zh-v1.5").exists() else "BAAI/bge-small-zh-v1.5"
SOURCE_DIR = HERE / "data" / "source"
DB_DIR = HERE / "data" / "chroma_db"
COLLECTION = "equity_reports"
DSA_REPORTS = r"C:\0_MyData\FOR_PYTHON\daily_stock_analysis-main\reports"


def sync_source() -> int:
    """Copy latest reports from the production DSA directory."""
    SOURCE_DIR.mkdir(parents=True, exist_ok=True)
    n = 0
    if os.path.isdir(DSA_REPORTS):
        for f in Path(DSA_REPORTS).glob("*.md"):
            dst = SOURCE_DIR / f.name
            if not dst.exists() or dst.stat().st_mtime < f.stat().st_mtime:
                shutil.copy2(f, dst)
                n += 1
    return n


def build() -> None:
    chunks = parse_dir(SOURCE_DIR)
    if not chunks:
        raise SystemExit("no source documents found — check data/source/")

    model = SentenceTransformer(MODEL_NAME)
    client = chromadb.PersistentClient(path=str(DB_DIR))
    col = client.get_or_create_collection(
        COLLECTION, metadata={"hnsw:space": "cosine"}
    )

    # bge family: prepend the retrieval instruction to QUERIES only (docs raw).
    ids, docs, metas = [], [], []
    for i, c in enumerate(chunks):
        cid = f"{c['metadata']['source']}#{i}"
        if cid in set(col.get(ids=[cid])["ids"]):
            continue
        ids.append(cid)
        docs.append(c["text"])
        metas.append(c["metadata"])

    if not ids:
        print(f"up-to-date: {col.count()} chunks already indexed")
        return

    embeddings = model.encode(docs, batch_size=32, show_progress_bar=True,
                              normalize_embeddings=True)
    col.upsert(ids=ids, documents=docs, embeddings=embeddings.tolist(), metadatas=metas)
    print(f"ingested {len(ids)} chunks -> {col.count()} total in collection '{COLLECTION}'")


if __name__ == "__main__":
    synced = sync_source()
    print(f"synced {synced} new/updated file(s) from DSA reports/")
    build()
