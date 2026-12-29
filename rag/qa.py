"""CLI Q&A over the report knowledge base: hybrid retrieve -> LLM answer with citations.

Usage:
    python qa.py "节后首日市场结构怎么看"
Requires LLM credentials via environment (litellm-compatible), e.g. OPENAI_API_KEY.
"""
from __future__ import annotations

import sys

from retrieve import search

SYSTEM = (
    "你是投研助手。只依据提供的参考片段回答问题；"
    "若参考片段不足以回答，请直说不足。回答末尾列出引用的报告日期与章节。"
)


def answer(question: str, top_k: int = 5) -> str:
    hits = search(question, top_k=top_k)
    if not hits:
        return "知识库为空或未命中，请先运行 ingest.py。"
    context = "\n\n---\n\n".join(
        f"[{h['metadata']['date']} {h['metadata']['section']}]\n{h['text']}" for h in hits
    )
    from litellm import completion  # deferred: only needed when generating
    resp = completion(
        model=os.environ.get("RAG_LLM_MODEL", "openai/gpt-4o-mini"),
        messages=[
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"参考片段：\n{context}\n\n问题：{question}"},
        ],
        temperature=0.2,
    )
    return resp["choices"][0]["message"]["content"]


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print('usage: python qa.py "你的问题"')
        raise SystemExit(1)
    import os  # noqa: E402
    print(answer(sys.argv[1]))
