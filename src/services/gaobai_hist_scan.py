# -*- coding: utf-8 -*-
"""全市场扫描 4-6 月连板股（并发加速版）

改进：ThreadPoolExecutor 16 并发，绕过 TencentFetcher 的滞后重试延时
输出：chan_backtest/gaobai_hist_pool.json
"""
import os, sys, json, time
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_provider.tencent_fetcher import TencentFetcher

START, END = "2026-04-01", "2026-07-31"
LOG = r"chan_backtest\gaobai_hist_scan.log"
open(LOG, "w", encoding="utf-8").close()

def log(m):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(m + "\n")

# 本地索引拿代码
idx = json.load(open(r"data\cache\stocks.index.json", encoding="utf-8"))
codes, names = [], {}
for it in idx:
    if not isinstance(it, (list, tuple)) or len(it) < 3:
        continue
    code, name = str(it[1]).strip(), str(it[2]).strip()
    if len(code) != 6 or not code.isdigit():
        continue
    if code.startswith(("688", "920", "8", "4")):
        continue
    if not code.startswith(("0", "3", "6")):
        continue
    codes.append(code); names[code] = name
codes = list(dict.fromkeys(codes))
print(f"A股代码: {len(codes)} 只（16 并发）", flush=True)
log(f"A股代码: {len(codes)}")
t0 = time.time()

# 每线程独立 fetcher（避免共享状态）
def scan_one(code):
    try:
        f = TencentFetcher()
        df = f.get_daily_data(code, days=200)
        if df is None or len(df) < 30:
            return None
        df["date"] = df["date"].astype(str).str[:10]
        mask = (df["date"] >= START) & (df["date"] <= END)
        if mask.sum() < 5:
            return None
        sub = df[mask].reset_index(drop=True)
        closes = sub["close"].astype(float)
        pct = closes.pct_change()
        cnt3 = (pct >= 0.095).rolling(3).sum().max()
        g20 = ((closes - closes.shift(20)) / closes.shift(20)).max()
        hit3 = cnt3 is not None and cnt3 == cnt3 and cnt3 >= 3
        hit20 = g20 is not None and g20 == g20 and g20 > 0.60
        if hit3 or hit20:
            return {"code": code, "name": names.get(code, ""),
                    "max_3lianban": float(cnt3) if (cnt3 == cnt3) else 0,
                    "max_gain20d": float(g20) if (g20 == g20) else 0}
    except Exception:
        return None
    return None

pool = []
done = 0
with ThreadPoolExecutor(max_workers=16) as ex:
    futs = {ex.submit(scan_one, c): c for c in codes}
    for fu in as_completed(futs):
        done += 1
        r = fu.result()
        if r:
            pool.append(r)
            log(f"  命中 {r['name']}({r['code']}) 3连板{r['max_3lianban']:.0f} 20日{r['max_gain20d']*100:.1f}%")
        if done % 500 == 0:
            msg = f"进度 {done}/{len(codes)} 命中{len(pool)} 耗时{time.time()-t0:.0f}s"
            print(msg, flush=True); log(msg)

out = os.path.join("chan_backtest", "gaobai_hist_pool.json")
with open(out, "w", encoding="utf-8") as f:
    json.dump({"start": START, "end": END, "pool": pool}, f, ensure_ascii=False, indent=1)
msg = f"DONE 候选池 {len(pool)} 只 耗时{time.time()-t0:.0f}s -> {out}"
print(msg, flush=True); log(msg)