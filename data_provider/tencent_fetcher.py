"""Tencent public-quote fetcher: daily/weekly/minute K-lines as DataFrames.

Data source: Tencent public quote endpoints (qt.gtimg.cn / ifzq.gtimg.cn).
No API key required. Symbols: 6-digit A-share/ETF/index codes (market prefix
optional, auto-detected; "sh600000" style also accepted).
"""
from __future__ import annotations

import time
import requests
import pandas as pd

_DAILY_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_MINUTE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "Mozilla/5.0 (research-agent; personal project)"})

_PERIODS = {"m5", "m15", "m30", "m60"}
_COL_RENAMES = {"open": "open", "close": "close", "high": "high", "low": "low", "volume": "volume"}


def _normalize_symbol(code: str) -> str:
    """'600000'->'sh600000', '000001'->'sz000001', 'sh600000' stays, '399300'->'sz399300'."""
    c = str(code).strip().lower()
    if c[:2] in ("sh", "sz"):
        return c
    digits = "".join(ch for ch in c if ch.isdigit())
    if not digits:
        raise ValueError(f"unrecognized symbol: {code!r}")
    head = digits[0]
    if digits.startswith("399"):
        return "sz" + digits
    if head in ("6", "9", "5"):
        return "sh" + digits
    if head in ("0", "1", "2", "3", "7", "8"):
        # 000001xx index codes passed as 6-digit indices default to sz for 399,
        # 0-prefix A-shares are sz; 8xx/4xx BJ kept as-is (bj) - rarely used here.
        return "sz" + digits
    return "sz" + digits


def _get(url: str, params: dict, retries: int = 3):
    last = None
    for i in range(retries):
        try:
            r = _SESSION.get(url, params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"quote request failed: {last}")


_COLS = ["date", "open", "close", "high", "low", "volume", "amount"]


def _kline_df(symbol: str, rows) -> "pd.DataFrame":
    if not rows:
        return pd.DataFrame(columns=_COLS)
    # Tencent rows are variable-width (6 or 7 fields); field 7 is amount when present.
    # Parse by index like the production fetcher, defaulting missing fields to None.
    records = [
        {
            "date": r[0],
            "open": r[1],
            "close": r[2],
            "high": r[3],
            "low": r[4],
            "volume": r[5] if len(r) > 5 else None,
            "amount": r[6] if len(r) > 6 else None,
        }
        for r in rows
        if isinstance(r, (list, tuple)) and len(r) >= 6
    ]
    df = pd.DataFrame.from_records(records, columns=_COLS)
    for col in ("open", "close", "high", "low", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "close"]).reset_index(drop=True)
    return df


class TencentFetcher:
    """Minimal dependency-free quote fetcher used across the research modules."""

    def __init__(self, pause: float = 0.25):
        self.pause = pause

    # -- daily / weekly -------------------------------------------------
    def get_daily_data(self, code: str, days: int = 300) -> "pd.DataFrame":
        return self._history(code, "day", days)

    def get_weekly_data(self, code: str, days: int = 300) -> "pd.DataFrame":
        return self._history(code, "week", days)

    def _history(self, code: str, kline: str, days: int) -> "pd.DataFrame":
        symbol = _normalize_symbol(code)
        count = max(int(days), 10)
        payload = _get(_DAILY_URL, {"param": f"{symbol},{kline},,,{count},qfq"})
        node = payload.get("data", {}).get(symbol, {})
        rows = node.get(f"qfq{kline}") or node.get(kline) or []
        df = _kline_df(symbol, rows)
        return df.tail(max(int(days * 0.6), 1)).reset_index(drop=True) if kline == "week" else df

    # -- minute ----------------------------------------------------------
    def get_minute_data(self, code: str, period: str = "m30", count: int = 800) -> "pd.DataFrame":
        symbol = _normalize_symbol(code)
        p = period if period in _PERIODS else "m30"
        payload = _get(_MINUTE_URL, {"param": f"{symbol},{p},,,{count}"})
        node = payload.get("data", {}).get(symbol, {})
        rows = node.get(p) or []
        df = _kline_df(symbol, rows)
        if df.empty:
            return df
        ts = df["date"].astype(str)
        df["date"] = ts.str[:4] + "-" + ts.str[4:6] + "-" + ts.str[6:8] + " " + ts.str[8:10] + ":" + ts.str[10:12]
        return df.tail(int(count)).reset_index(drop=True)

    # -- convenience ------------------------------------------------------
    def get_stock_name(self, code: str) -> str:
        symbol = _normalize_symbol(code)
        try:
            txt = _SESSION.get(f"https://qt.gtimg.cn/q={symbol}", timeout=10).text
            return txt.split("~")[1] if "~" in txt else symbol
        except Exception:  # noqa: BLE001
            return symbol
