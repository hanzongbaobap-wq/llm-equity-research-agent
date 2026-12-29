"""MCP server exposing the equity-research agent platform as standard tools.

Any MCP-compatible client (Claude, IDE agents, custom orchestrators) can call
these tools directly. Runs on stdio transport:

    python mcp_server.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "rag"))
sys.path.insert(0, r"C:\Users\hanzo\openclaw\skills")  # chan.py (external Chan-theory lib)

from mcp.server.mcpserver import MCPServer  # noqa: E402

server = MCPServer(
    name="equity-research-agent",
    instructions=(
        "A-share research tools: market data (Tencent quotes), Chan-theory "
        "structure analysis, hybrid search over historical market reviews, "
        "and full-text report retrieval. All data from public quote endpoints."
    ),
)


@server.tool()
def get_daily_bars(code: str, days: int = 60) -> list[dict]:
    """Daily K-line rows (date/open/close/high/low/volume) for an A-share/ETF/index symbol."""
    from data_provider.tencent_fetcher import TencentFetcher

    df = TencentFetcher().get_daily_data(code, days=days)
    return df.to_dict(orient="records")


@server.tool()
def chan_analysis(code: str, days: int = 300) -> dict:
    """Chan-theory structure analysis: fractals, pivots (zhongshu), buy/sell points."""
    from data_provider.tencent_fetcher import TencentFetcher
    from src.services.chan_pine_engine import analyze

    df = TencentFetcher().get_daily_data(code, days=days)
    return analyze(df)


@server.tool()
def search_reports(query: str, top_k: int = 5, date_from: str | None = None) -> list[dict]:
    """Hybrid (dense+BM25, RRF) search over historical market-review reports.

    date_from: optional 'YYYY-MM-DD' filter for time-scoped research.
    """
    from retrieve import search as rag_search

    return rag_search(query, top_k=top_k, date_from=date_from)


@server.tool()
def get_market_review(date: str) -> str:
    """Full text of one day's market-review report. date format: YYYY-MM-DD."""
    for cand in (ROOT / "rag" / "data" / "source", ROOT / "rag" / "data" / "source"):
        f = cand / f"market_review_{date.replace('-', '')}.md"
        if f.exists():
            return f.read_text(encoding="utf-8", errors="ignore")
    return f"no report found for {date}"


if __name__ == "__main__":
    server.run()  # stdio transport
