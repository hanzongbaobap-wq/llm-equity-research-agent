"""Markdown-aware chunking with section-path metadata.

Reports are structured markdown (H1 title -> H2 date/summary -> H3 sections).
We split on headings, keep the heading path as each chunk's section context,
and attach the report date (from filename) as filterable metadata.
"""
from __future__ import annotations

import re
from pathlib import Path

MAX_CHARS = 800  # soft cap; oversized sections are split on blank lines


def _date_from_filename(name: str) -> str:
    m = re.search(r"(\d{8})", name)
    if not m:
        return ""
    d = m.group(1)
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def _split_long(text: str, limit: int = MAX_CHARS) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, buf, size = [], [], 0
    for para in text.split("\n\n"):
        if size + len(para) > limit and buf:
            parts.append("\n\n".join(buf))
            buf, size = [], 0
        buf.append(para)
        size += len(para)
    if buf:
        parts.append("\n\n".join(buf))
    return parts


def parse_report(path: str | Path) -> list[dict]:
    """Parse one markdown report into section chunks with metadata."""
    raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    date = _date_from_filename(Path(path).name)
    source = Path(path).name

    chunks: list[dict] = []
    h1 = ""
    h2 = ""
    h3 = ""
    buf: list[str] = []

    def flush():
        if not buf:
            return
        text = "\n".join(buf).strip()
        buf.clear()
        if len(text) < 20:  # skip near-empty slabs
            return
        section = " > ".join(x for x in (h2 or h1, h3) if x)
        for piece in _split_long(text):
            chunks.append({
                "text": f"[{section}]\n{piece}" if section else piece,
                "metadata": {"date": date, "section": section, "source": source},
            })

    for line in raw.splitlines():
        h = re.match(r"^(#{1,3})\s+(.*)", line)
        if h:
            flush()
            level, title = len(h.group(1)), h.group(2).strip()
            if level == 1:
                h1 = title; h2 = ""; h3 = ""
            elif level == 2:
                h2 = title; h3 = ""
            else:
                h3 = title
            continue
        buf.append(line)
    flush()
    return chunks


def parse_dir(dirpath: str | Path) -> list[dict]:
    """Parse every markdown report in a directory (non-recursive)."""
    out: list[dict] = []
    for f in sorted(Path(dirpath).glob("*.md")):
        out.extend(parse_report(f))
    return out


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "."
    chunks = parse_dir(target)
    dates = sorted({c["metadata"]["date"] for c in chunks if c["metadata"]["date"]})
    print(f"chunks={len(chunks)} reports={len(dates)} dates={dates[:3]}...{dates[-3:] if len(dates) > 3 else ''}")
    print(f"avg_len={sum(len(c['text']) for c in chunks) // max(len(chunks), 1)} chars")
