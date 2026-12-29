# -*- coding: utf-8 -*-
"""高白股策略回测：用最近的三板以上股票验证能否抓到买点

方法：
  1. 拉最近 12 个交易日的涨停池，收集出现过「连板≥3」的股票
  2. 对每只跑 check_gaobai，看三级条件（日线三买 / 60分一笔 / 5分成段背驰）
  3. 对抓到的买点，用日线数据算信号后的前向收益（5/10日）
  4. 输出：抓到几只 / 各层级卡在哪 / 信号后表现

输出：chan_backtest/gaobai_backtest_YYYYMMDD_HHMM.json + 控制台摘要
"""
import json
import os
import sys
import time
import datetime as _dt

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
os.chdir(_PROJECT_ROOT)
os.environ.setdefault("HTTP_PROXY", "http://127.0.0.1:7897")
os.environ.setdefault("HTTPS_PROXY", "http://127.0.0.1:7897")

import akshare as ak
from src.services.gaobai_screen import check_gaobai, GAOBAI_PARAMS
from data_provider.tencent_fetcher import TencentFetcher

LOOKBACK_DAYS = 12
fetcher = TencentFetcher()

# ---- 1. 收集最近出现过连板≥3 的股票 ----
pool_map = {}
today = _dt.date.today()
for i in range(LOOKBACK_DAYS):
    d = (today - _dt.timedelta(days=i)).strftime("%Y%m%d")
    try:
        df = ak.stock_zt_pool_em(date=d)
        if df is None or df.empty or "连板数" not in df.columns:
            continue
        for _, r in df[df["连板数"] >= 3].iterrows():
            code = str(r["代码"]).zfill(6)
            name = str(r.get("名称", ""))
            lb = int(r["连板数"])
            if code not in pool_map or lb > pool_map[code]["lianban"]:
                pool_map[code] = {"code": code, "name": name, "lianban": lb, "date": d}
    except Exception as exc:
        print(f"[WARN] 涨停池 {d}: {str(exc)[:60]}")
    time.sleep(0.3)

print(f"最近 {LOOKBACK_DAYS} 个交易日出现过连板≥3 的股票: {len(pool_map)} 只\n")

# ---- 2. 逐只检测 ----
results = []
for info in sorted(pool_map.values(), key=lambda x: -x["lianban"]):
    code, name, lb = info["code"], info["name"], info["lianban"]
    try:
        r = check_gaobai(code, name, lb)
        if r is None:
            continue
        r["first_seen_date"] = info["date"]
        # 前向收益（用日线）
        d = fetcher.get_daily_data(code, days=60)
        if d is not None and len(d) > 5:
            closes = d["close"].astype(float)
            r["_last_close"] = float(closes.iloc[-1])
            # 连板顶之后的表现：从 first_seen_date 后一天算
            dates = d["date"].astype(str).str[:10].tolist()
            idx = next((i for i, dd in enumerate(dates) if dd >= info["date"][:4] + "-" + info["date"][4:6] + "-" + info["date"][6:]), None)
            if idx is not None and idx < len(closes) - 1:
                base = float(closes.iloc[idx])
                r["_since_signal"] = round((float(closes.iloc[-1]) - base) / base * 100, 2)
        results.append(r)
    except Exception as exc:
        print(f"[ERR] {name}({code}): {str(exc)[:80]}")
    time.sleep(0.3)

# ---- 3. 汇总 ----
actionable = [r for r in results if r.get("grade") == "actionable"]
wait = [r for r in results if r.get("grade") == "wait"]
excluded = [r for r in results if r.get("grade") == "excluded"]

print("=" * 70)
print(f"检测完成: {len(results)} 只")
print(f"  ✅ 可介入（三级全通）: {len(actionable)} 只")
print(f"  ⏳ 等待5分确认: {len(wait)} 只")
print(f"  ❌ 剔除: {len(excluded)} 只\n")

if actionable:
    print("--- ✅ 抓到买点的 ---")
    for r in actionable:
        print(f"  {r['name']}({r['code']}) {r['lianban']}板 20日{r.get('gain_20d')}%")
        print(f"     {r['reason']}")

print("\n--- ⏳ 等待5分确认（日线/60分通过，5分未成段或无背驰）---")
for r in wait[:15]:
    print(f"  {r['name']}({r['code']}) {r['lianban']}板: {r.get('reason','')[:90]}")

print("\n--- ❌ 剔除（卡在日线三买）---")
for r in excluded[:15]:
    print(f"  {r['name']}({r['code']}) {r['lianban']}板: {r.get('reason','')[:90]}")

out = os.path.join("chan_backtest", f"gaobai_backtest_{_dt.datetime.now().strftime('%Y%m%d_%H%M')}.json")
os.makedirs("chan_backtest", exist_ok=True)
with open(out, "w", encoding="utf-8") as f:
    json.dump({"pool_size": len(pool_map), "results": results,
               "actionable": len(actionable), "wait": len(wait), "excluded": len(excluded)},
              f, ensure_ascii=False, indent=1, default=str)
print(f"\n详情: {out}")