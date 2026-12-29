# -*- coding: utf-8 -*-
"""高白股累计池 · 初始化扫描（8/13 ~ 9/13 连板股，筛未走坏的入池）

判定：
  入选：期间出现过 连板≥3 或 20日涨幅>60%
  状态：
    - actionable：日线三买结构成立（顶分型→底分型，底未破起涨位）
    - tracking  ：连板后调整中/仍上涨（结构未走坏，继续追踪）
    - dropped   ：已跌破起涨位（走坏，不入池）

输出：chan_backtest/gaobai_track_pool.json
"""
import os, sys, json, time
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_provider.tencent_fetcher import TencentFetcher
from src.services.chan_pine_engine import analyze

START, END = "2026-08-13", "2026-09-13"
OUT = r"chan_backtest\gaobai_track_pool.json"
LOG = r"chan_backtest\gaobai_pool_init.log"
open(LOG, "w", encoding="utf-8").close()

def log(m):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(m + "\n")

# A 股代码
idx = json.load(open(r"data\cache\stocks.index.json", encoding="utf-8"))
codes, names = [], {}
for it in idx:
    if not isinstance(it, (list, tuple)) or len(it) < 3:
        continue
    code, name = str(it[1]).strip(), str(it[2]).strip()
    if len(code) != 6 or not code.isdigit():
        continue
    if code.startswith(("688", "920", "8", "4")) or not code.startswith(("0", "3", "6")):
        continue
    codes.append(code); names[code] = name
codes = list(dict.fromkeys(codes))
print(f"A股: {len(codes)} 只", flush=True)
log(f"A股: {len(codes)}")

def scan_one(code):
    try:
        f = TencentFetcher()
        df = f.get_daily_data(code, days=200)
        if df is None or len(df) < 30:
            return None
        df["date"] = df["date"].astype(str).str[:10]
        dates = df["date"].tolist()
        closes = df["close"].astype(float)
        lows = df["low"].astype(float).tolist()
        mask = (df["date"] >= START) & (df["date"] <= END)
        if mask.sum() < 5:
            return None
        sub = df[mask].reset_index(drop=True)
        sc = sub["close"].astype(float)
        pct = sc.pct_change()
        cnt3 = (pct >= 0.095).rolling(3).sum().max()
        g20 = ((sc - sc.shift(20)) / sc.shift(20)).max()
        hit3 = cnt3 is not None and cnt3 == cnt3 and cnt3 >= 3
        hit20 = g20 is not None and g20 == g20 and g20 > 0.60
        if not (hit3 or hit20):
            return None
        # 找首板日（窗口内第一个涨停）
        first_lu_idx = None
        for i in range(1, len(sub)):
            if pct.iloc[i] >= 0.095:
                first_lu_idx = i
                break
        first_lu_date = sub["date"].iloc[first_lu_idx] if first_lu_idx is not None else sub["date"].iloc[0]
        # 状态判断：当前价 vs 起涨位（首板日前60日最低）
        cur = float(closes.iloc[-1])
        gi = dates.index(first_lu_date)
        base_low = min(closes.iloc[max(0, gi - 60):gi + 1])
        # 日线三买结构
        res = analyze(df, period="day")
        fr = [x for x in res["fractals"] if dates[x.x] >= first_lu_date]
        top = bottom = None
        for i in range(len(fr) - 1, 0, -1):
            if fr[i - 1].kind == 1 and fr[i].kind == -1:
                top, bottom = fr[i - 1], fr[i]
                break
        state = "tracking"
        note = ""
        if cur <= base_low:
            state = "dropped"
            note = f"跌破起涨位{base_low:.2f}"
        elif top is not None and bottom is not None and bottom.price > base_low:
            state = "actionable"
            note = f"日线三买（底{bottom.price:.2f} > 起涨位{base_low:.2f}）"
        elif top is not None and bottom is None:
            state = "tracking"
            note = "连板后已出顶分型·调整中"
        else:
            state = "tracking"
            note = "连板后未见完整分型"
        return {"code": code, "name": names.get(code, ""),
                "first_limit_up": first_lu_date,
                "max_3lianban": float(cnt3) if (cnt3 == cnt3) else 0,
                "max_gain20d": float(g20) if (g20 == g20) else 0,
                "cur_price": round(cur, 2), "base_low": round(base_low, 2),
                "status": state, "note": note}
    except Exception:
        return None

pool, done, t0 = [], 0, time.time()
with ThreadPoolExecutor(max_workers=16) as ex:
    futs = {ex.submit(scan_one, c): c for c in codes}
    for fu in as_completed(futs):
        done += 1
        try:
            r = fu.result()
            if r:
                pool.append(r)
                log(f"  {r['name']}({r['code']}) 首板{r['first_limit_up']} {r['status']} {r['note']}")
        except Exception:
            pass
        if done % 500 == 0:
            msg = f"进度 {done}/{len(codes)} 命中{len(pool)} 耗时{time.time()-t0:.0f}s"
            print(msg, flush=True); log(msg)

tracked = [p for p in pool if p["status"] != "dropped"]
dropped = [p for p in pool if p["status"] == "dropped"]
doc = {"updated_at": time.strftime("%Y-%m-%d %H:%M"), "range": [START, END],
       "pool": tracked, "dropped_count": len(dropped), "all_count": len(pool)}
with open(OUT, "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False, indent=1)
print(f"\nDONE 入池 {len(tracked)} 只（剔除已走坏 {len(dropped)} 只）-> {OUT}", flush=True)
log(f"DONE 入池{len(tracked)} 剔除{len(dropped)}")
for p in tracked:
    print(f"  [{p['status']}] {p['name']}({p['code']}) 首板{p['first_limit_up']} {p['note']}")