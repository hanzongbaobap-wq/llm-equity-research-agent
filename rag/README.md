# rag/ — Retrieval-Augmented Generation over research reports

> Answer questions against the platform's accumulated market-review reports with
> **hybrid retrieval (dense + sparse, RRF-fused)**, **metadata filtering**, and
> **cited LLM generation**.

## Why this exists

The agent platform generates a daily market review. Over months those reports
become an unsearchable pile — "what did we say about market structure after the
last holiday?" shouldn't require memory or scrollback. This module turns the
report archive into a queryable knowledge base.

## Pipeline

```
source/*.md (synced from production reports)
   │  chunking.py  — markdown-heading split, heading-path section context,
   │                 date extracted from filename -> filterable metadata
   ▼
ingest.py  — BAAI/bge-small-zh-v1.5 embeddings (normalized) -> Chroma
   │            (cosine HNSW; local persistence, upsert-safe by id)
   ▼
retrieve.py — dense (Chroma) + sparse (BM25, char-level tokenizer) + RRF fusion
   │            optional metadata filter (e.g. date >= 2026-10-01)
   ▼
qa.py      — LiteLLM generation, answers restricted to retrieved context,
             responses cite report date + section
```

## Design decisions (and the trade-offs behind them)

| Decision | Why |
|---|---|
| Split on markdown headings, keep heading path | Reports are structured; heading path ("2026-10-08 大盘复盘 > 二、指数结构") is both context and citation. Arbitrary fixed-size windows would shred the section logic. |
| Soft 800-char cap with paragraph re-grouping | Keeps chunks self-contained without splitting tables/bullets mid-thought. |
| bge-small-zh-v1.5, normalized, CPU-friendly | Strong Chinese embedding at tiny size; retrieval instruction prefix added to **queries only** (per BGE card). |
| BM25 fused via Reciprocal Rank Fusion | Dense retrieval misses exact tokens (stock codes, dates); char-level BM25 catches them; RRF merges without score calibration. |
| Metadata (`date`, `section`, `source`) stored per chunk | Enables time-scoped queries ("only October reports") — critical for financial context staleness. |
| Citations enforced in the QA prompt | Answers must be traceable to a dated report; untraceable claims are treated as insufficient context, not hallucinated. |

## Usage

```bash
pip install -r requirements.txt          # + sentence-transformers chromadb rank_bm25
python ingest.py                        # sync production reports -> embed -> index
python retrieve.py "节后首日市场结构怎么看"
python qa.py "节后首日市场结构怎么看"      # needs LLM credentials in env
```

Model weights load from `data/models/bge-small-zh-v1.5` when present
(Download via ModelScope for CN network), else from HuggingFace.

## Evaluation

Self-built eval set in progress: ~30 question / expected-source / answer
triples sampled from the report archive, measuring **retrieval recall@5**
against the known source report and answer faithfulness against retrieved
context. Results will be recorded here once the set is finalized.

## Files

| File | Role |
|---|---|
| `chunking.py` | heading-aware split + metadata extraction |
| `ingest.py` | sync source docs, embed, upsert into Chroma |
| `retrieve.py` | hybrid dense+sparse search with RRF fusion |
| `qa.py` | CLI Q&A with citation-enforced generation |
