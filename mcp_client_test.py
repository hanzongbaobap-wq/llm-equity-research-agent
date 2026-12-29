"""Smoke-test the MCP server over stdio: list tools, call them, parse both
structured and text content (MCP 2.x compatibility)."""
import asyncio
import json
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).parent


def parse(res):
    """MCP 2.x returns structuredContent for typed tools; fall back to text blocks."""
    sc = getattr(res, "structuredContent", None)
    if sc is not None:
        # unwrap common envelope: {"result": ...} / {"items": ...} / raw
        if isinstance(sc, dict) and len(sc) == 1:
            return next(iter(sc.values()))
        return sc
    if res.content:
        txt = res.content[0].text
        if txt:
            try:
                return json.loads(txt)
            except json.JSONDecodeError:
                return txt
    return None


async def main() -> None:
    params = StdioServerParameters(
        command="python", args=[str(HERE / "mcp_server.py")], cwd=str(HERE)
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("TOOLS:", [t.name for t in tools.tools])

            res = await session.call_tool("get_daily_bars", {"code": "600519", "days": 20})
            rows = parse(res) or []
            if isinstance(rows, dict):
                rows = rows.get("result", rows)
            print(f"BARS: {len(rows)} rows, first={rows[0]['date'] if isinstance(rows, list) and rows else 'N/A'}")

            res = await session.call_tool(
                "search_reports", {"query": "节后首日市场结构怎么看", "top_k": 3}
            )
            hits = parse(res) or []
            if isinstance(hits, dict):
                hits = hits.get("result", hits)
            print(f"SEARCH: {len(hits)} hits" + (f", top={hits[0]['metadata']['date']}" if isinstance(hits, list) and hits else ""))

            res = await session.call_tool("chan_analysis", {"code": "600519", "days": 120})
            data = parse(res)
            print(f"CHAN: {'OK keys=' + str(list(data)[:5]) if isinstance(data, dict) else repr(data)[:120]}")


if __name__ == "__main__":
    asyncio.run(main())
