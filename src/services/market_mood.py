# -*- coding: utf-8 -*-
"""大盘情绪服务: 复盘统计(market_review_stats) + 指数序列(market_index_daily) + 汇总卡。

数据由 tmp_mood_backfill.py 回填（TDX 全市场扫描 + 腾讯尾部合并），服务层只读。
"""
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "stock_analysis.db"

COLS = ["date", "amount_wan", "down", "below5", "below3", "limit_up", "limit_dn",
        "b3", "b4", "b5", "top", "wei_above_pct", "zhong_above_pct", "da_above_pct",
        "above5_pct", "wei_total", "zhong_total", "da_total", "up", "total", "amt_ma20",
        "temperature", "breadth_score", "momentum_score", "speculative_score", "moneyflow_score"]

PHASE_WEIGHTS = {
    "oscillation": {"marketBreadth": 0.30, "momentum": 0.30, "speculative": 0.25, "moneyFlow": 0.15},
    "bull":        {"marketBreadth": 0.35, "momentum": 0.40, "speculative": 0.15, "moneyFlow": 0.10},
    "bear":        {"marketBreadth": 0.25, "momentum": 0.20, "speculative": 0.40, "moneyFlow": 0.15},
}


def _db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "mood_backfill.py"
_MARKER = Path(__file__).resolve().parents[2] / "data" / "mood_backfill.running"
_TDX_SAMPLE = [r"C:\new_tdx64\vipdoc\sh\lday\sh600519.day",
               r"C:\new_tdx64\vipdoc\sz\lday\sz000001.day",
               r"C:\new_tdx64\vipdoc\sh\lday\sh000001.day"]
_bf_lock = threading.Lock()


def _tdx_last_date(path: str) -> int:
    try:
        size = os.path.getsize(path)
        if size < 32:
            return 0
        with open(path, "rb") as f:
            f.seek(size - 32)
            return struct.unpack("<I", f.read(4))[0]
    except Exception:
        return 0


def ensure_today_backfill() -> bool:
    """打开情绪页时的懒触发: 最新复盘日 < 今天 且过了 15:07 且 TDX 已盘后下载 → 后台拉起回填。
    返回是否回填中(前端据此显示"数据更新中"并轮询)。标记文件自过期 15 分钟, 崩溃后自动重试。"""
    now = time.time()
    today = time.strftime("%Y-%m-%d")
    try:
        if now < time.mktime(time.strptime(today + " 15:07", "%Y-%m-%d %H:%M")):
            return False
    except Exception:
        return False
    with _bf_lock:
        if _MARKER.exists() and now - _MARKER.stat().st_mtime < 900:
            return True
        try:
            con = _db()
            row = con.execute("SELECT MAX(date) AS d FROM market_review_stats").fetchone()
            con.close()
            latest = (row["d"] if row else None) or ""
        except Exception:
            latest = ""
        if latest >= today:
            return False
        if any(_tdx_last_date(p) < int(today.replace("-", "")) for p in _TDX_SAMPLE):
            return False  # 宝哥还没盘后下载, 不空跑
        try:
            _MARKER.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
            flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            subprocess.Popen([sys.executable, "-X", "utf8", str(_SCRIPT)],
                             cwd=str(_SCRIPT.parent), stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=flags)
            return True
        except Exception:
            try:
                _MARKER.unlink()
            except Exception:
                pass
            return False


def get_review_stats(start=None, end=None, limit=None):
    """复盘统计序列，默认升序（图表友好）。表未建时返回空。"""
    try:
        con = _db()
        q = "SELECT * FROM market_review_stats"
        cond, args = [], []
        if start:
            cond.append("date >= ?")
            args.append(start)
        if end:
            cond.append("date <= ?")
            args.append(end)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY date" + (" DESC LIMIT %d" % limit if limit else "")
        rows = [dict(r) for r in con.execute(q, args).fetchall()]
        con.close()
    except sqlite3.OperationalError:
        return []
    rows.reverse()
    return rows


def get_index_changes(start=None, end=None):
    """指数序列（上证/深成/创业板/中证1000/全A），升序。表未建时返回空。"""
    try:
        con = _db()
        q = "SELECT series AS short_name, date, close, pct AS pct_change, amount FROM market_index_daily"
        cond, args = [], []
        if start:
            cond.append("date >= ?")
            args.append(start)
        if end:
            cond.append("date <= ?")
            args.append(end)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " ORDER BY date"
        rows = [dict(r) for r in con.execute(q, args).fetchall()]
        con.close()
    except sqlite3.OperationalError:
        return []
    return rows


def get_summary(phase="oscillation"):
    """最新一日汇总卡：温度(按行情判定权重重算) + 核心指标 + vs 昨日。打开即自动补当日(TDX 就绪时)。"""
    backfilling = ensure_today_backfill()
    rows = get_review_stats(limit=2)
    if not rows:
        return {"ok": False, "reason": "no data (run backfill)", "backfilling": backfilling}
    latest, prev = rows[-1], (rows[-2] if len(rows) > 1 else None)
    w = PHASE_WEIGHTS.get(phase, PHASE_WEIGHTS["oscillation"])
    temp = (w["marketBreadth"] * latest["breadth_score"]
            + w["momentum"] * latest["momentum_score"]
            + w["speculative"] * latest["speculative_score"]
            + w["moneyFlow"] * latest["moneyflow_score"])
    out = {
        "ok": True,
        "backfilling": backfilling,
        "date": latest["date"],
        "phase": phase,
        "temperature": round(temp, 1),
        "components": {
            "marketBreadth": latest["breadth_score"],
            "momentum": latest["momentum_score"],
            "speculative": latest["speculative_score"],
            "moneyFlow": latest["moneyflow_score"],
        },
        "amount_wan": latest["amount_wan"],
        "amount_delta_yi": round((latest["amount_wan"] - prev["amount_wan"]) * 10000) if prev else None,
        "top_board": latest["top"],
        "limit_up": latest["limit_up"],
        "limit_down": latest["limit_dn"],
        "updown_ratio": round(latest["up"] / latest["down"], 2) if latest["down"] else None,
        "down_count": latest["down"],
        "up_count": latest["up"],
        "below5": latest["below5"],
        "below3": latest["below3"],
        "above5_pct": latest["above5_pct"],
        "layers": {
            "da": {"total": latest["da_total"], "above_pct": latest["da_above_pct"]},
            "zhong": {"total": latest["zhong_total"], "above_pct": latest["zhong_above_pct"]},
            "wei": {"total": latest["wei_total"], "above_pct": latest["wei_above_pct"]},
        },
    }
    return out
