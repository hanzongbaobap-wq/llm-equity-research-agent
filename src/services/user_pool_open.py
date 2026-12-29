# -*- coding: utf-8 -*-
"""9:25 竞价偏见扫描（宝哥 2026-09-11 新增）

把 day 池所有标的（含昨晚没出信号的）在竞价后查一遍：
  1. 每只 30分信号状态（昨晚已确认 / 今晨是否新出）
  2. 竞价价 vs 30分信号关键位 → 竞价是否认可信号
  3. day 池整体当日偏见（高开认可 vs 低开不认可）

用法：python -X utf8 user_pool_open.py
"""
import json
import os
import re
import sys
import time
import urllib.request

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.services.chan_pine_screen import (  # noqa: E402
    _eval_stock,
    _MAX_AGE,
    _fetch_df,
)
from src.services.user_pool_scan import _resolve, _load_name_code_map  # noqa: E402
from data_provider.tencent_fetcher import TencentFetcher  # noqa: E402

WATCHLIST_PATH = os.path.join(_PROJECT_ROOT, "chan_backtest", "user_watchlist.json")


def fetch_quotes(codes):
    """批量拉腾讯实时行情，返回 {code: {price, pct, open, high, low}}"""
    _load_name_code_map()
    out = {}
    for i in range(0, len(codes), 60):
        batch = codes[i:i + 60]
        pref = []
        for c in batch:
            p = "sz" if c[0] in "03" else "sh"
            pref.append(p + c)
        url = "http://qt.gtimg.cn/q=" + ",".join(pref)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=15).read().decode("gbk")
            for line in raw.strip().split(";"):
                if "~" not in line:
                    continue
                parts = line.split("~")
                if len(parts) < 40:
                    continue
                code = parts[2]
                try:
                    out[code] = {
                        "price": float(parts[3]),
                        "pct": float(parts[32]) if parts[32] else 0,
                        "open": float(parts[5]) if parts[5] else 0,
                        "high": float(parts[33]) if parts[33] else 0,
                        "low": float(parts[34]) if parts[34] else 0,
                    }
                except (TypeError, ValueError):
                    continue
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] 行情批量拉取失败: {exc}")
        time.sleep(0.3)
    return out


def main():
    with open(WATCHLIST_PATH, encoding="utf-8") as f:
        wl = json.load(f)
    day_names = wl["pools"]["day"]
    fetcher = TencentFetcher()

    codes = [_resolve(n) for n in day_names]
    codes = [c for c in codes if c]
    quotes = fetch_quotes(codes)

    rows = []
    for name in day_names:
        code = _resolve(name)
        if not code:
            continue
        q = quotes.get(code)
        if not q or q["price"] <= 0:
            rows.append({"name": name, "code": code, "quote": None, "sig": None, "bias": "无行情"})
            continue
        # 30分信号（用已收盘K线，剔除未收盘）
        try:
            df = _fetch_df(fetcher, code, "m30")
            ev = _eval_stock(code, df, "m30", _MAX_AGE.get("m30", 40))
            sig = ev["signal"] if ev else None
            sig_price = ev["price"] if ev else None
        except Exception:  # noqa: BLE001
            sig, sig_price = None, None
        # 竞价偏见
        if sig and sig_price and sig_price > 0:
            gap = (q["price"] - sig_price) / sig_price * 100
            if q["open"] > 0 and sig_price > 0:
                open_gap = (q["open"] - sig_price) / sig_price * 100
            else:
                open_gap = gap
            if open_gap > 0.5:
                bias = f"高开{open_gap:+.1f}% 认可信号"
            elif open_gap < -1.0:
                bias = f"低开{open_gap:+.1f}% 不认可·谨慎"
            else:
                bias = f"平开{open_gap:+.1f}% 中性观察"
        else:
            open_ref = q["prev_close"] if "prev_close" in q else 0
            bias = f"无30分信号 竞价{q['pct']:+.1f}%" if q["pct"] != 0 else "无信号·竞价观望"
        rows.append({"name": name, "code": code, "sig": sig, "sig_price": sig_price,
                     "price": q["price"], "open": q["open"], "pct": q["pct"], "bias": bias})

    # 输出
    print("=== day 池 9:25 竞价偏见 ===")
    for r in rows:
        if r.get("quote") is None:
            print(f"  {r['name']}({r['code']}): {r['bias']}")
            continue
        sig_txt = r["sig"] if r.get("sig") else "无信号"
        print(f"  {r['name']}({r['code']}) 竞价{r['price']:.2f}({r['pct']:+.1f}%) | 30分:{sig_txt} | {r['bias']}")

    # 汇总偏见
    opens = [r for r in rows if r.get("quote")]
    up = sum(1 for r in opens if r.get("pct", 0) > 0)
    down = sum(1 for r in opens if r.get("pct", 0) < 0)
    print(f"\n=== 偏见汇总：红 {up} / 绿 {down} / 共 {len(opens)} ===")
    if up >= down * 1.5:
        print("day 池整体偏多（竞价多数高开认可信号）")
    elif down >= up * 1.5:
        print("day 池整体偏弱（竞价多数低开或破位）")
    else:
        print("day 池分歧（竞价涨跌互现，个股信号为准）")

    out = os.path.join(_PROJECT_ROOT, "chan_backtest",
                       f"open_bias_{time.strftime('%Y-%m-%d')}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    print(f"存档: {out}")


if __name__ == "__main__":
    main()