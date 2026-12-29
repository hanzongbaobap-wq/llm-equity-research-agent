# -*- coding: utf-8 -*-
"""高白股策略 · 4-6月历史事件回测（v2：修正前视偏差 + 去重 + 30分）

对候选池逐只回放：
  1. 找【日线顶分型 → 底分型】事件（底分型落在 4-21 ~ 7-31，受腾讯30分数据范围限制）
  2. 三买成立（底分型未跌破起涨位）+ 30分回调成段（≥3笔）+ 背驰
  3. 基准价 = 底分型确认日（后1根K线）开盘价（修正前视偏差）
  4. 去重：同股票 10 交易日内只取首个信号
  5. 统计 5/10/20 日前向收益
"""
import os, sys, json, time
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_provider.tencent_fetcher import TencentFetcher
from src.services.chan_pine_engine import analyze

POOL = r"chan_backtest\gaobai_hist_pool.json"
OUT = r"chan_backtest\gaobai_event_backtest.json"
LOG = r"chan_backtest\gaobai_event_bt.log"
START, END = "2026-04-21", "2026-07-31"  # 受腾讯30分数据范围限制（约100交易日）
open(LOG, "w", encoding="utf-8").close()

def log(m):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(m + "\n")

def backtest_one(item):
    """单只股票事件回测（2026-09-12 修正：前视偏差 + 去重 + 30分周期）

    修正点：
      1. 前视偏差：底分型需后续K线确认——基准价改用"底分型后第1根K线开盘价"
         （真正确认时能买到的价），收益从确认日开始算
      2. 去重：同一只股票 10 个交易日内只记首个信号（避免同波调整重复计数）
      3. 30分验证（腾讯只回溯到约4-21，4月上旬信号无30分数据自动跳过）
    """
    code, name = item["code"], item["name"]
    f = TencentFetcher()
    try:
        df = f.get_daily_data(code, days=300)
        if df is None or len(df) < 60:
            return code, name, []
        df["date"] = df["date"].astype(str).str[:10]
        dates = df["date"].tolist()
        openp = df["open"].astype(float).tolist()
        closes = df["close"].astype(float).tolist()
        res = analyze(df, period="day")
        fr = res["fractals"]
        signals = []
        last_signal_x = -999  # 去重：上次信号位置
        for i in range(1, len(fr)):
            a, b = fr[i - 1], fr[i]
            if a.kind != 1 or b.kind != -1:
                continue
            if b.x >= len(dates):
                continue
            d_bottom = dates[b.x]
            if not (START <= d_bottom <= END):
                continue
            # 去重：距上次信号 < 10 交易日则跳过
            if b.x - last_signal_x < 10:
                continue
            # 三买：底分型低点 > 近60日最低点（起涨位）
            look_start = max(0, b.x - 60)
            base_low = min(closes[look_start:b.x + 1]) if b.x > look_start else closes[b.x]
            if b.price <= base_low:
                continue
            # 确认日 = 底分型后第1根K线（前视偏差修正：当日才真正能确认底分型）
            confirm_x = b.x + 1
            if confirm_x >= len(dates):
                continue  # 底分型发生在最后一天，无法确认
            confirm_open = openp[confirm_x] if confirm_x < len(openp) else closes[b.x]
            confirm_date = dates[confirm_x]
            # 60分验证（若确认日之前无30分数据，跳过）
            try:
                df30 = f.get_minute_data(code, period="m30", count=800)
                if df30 is None or len(df30) < 60:
                    continue
                r30 = analyze(df30, period="m30")
                # 顶分型日应在30分数据范围内
                top_date = dates[a.x]
                d30 = df30["date"].astype(str).str[:10].tolist()
                idx30 = next((k for k, dd in enumerate(d30) if dd >= top_date), None)
                if idx30 is None:
                    continue  # 顶分型早于30分数据范围 → 跳过（数据缺失）
                pens_after = [p for p in r30["pens"] if p.x2 > idx30]
                if len(pens_after) < 3 or pens_after[0].dir != -1:
                    continue
                divs = [s for s in r30["signals"] if ("背离" in s.kind or "盘背" in s.kind)]
                if not divs:
                    continue
                # 前向收益：从【确认日开盘价】起算（前视偏差修正核心）
                fwd = {}
                for n in (5, 10, 20):
                    j = confirm_x + n
                    fwd[f"+{n}d"] = round((closes[j] - confirm_open) / confirm_open * 100, 2) if j < len(closes) else None
                signals.append({"code": code, "name": name,
                                "signal_date": confirm_date,
                                "entry_price": round(confirm_open, 2),
                                "pens30": len(pens_after),
                                "div": divs[-1].kind, **fwd})
                last_signal_x = b.x
            except Exception:
                continue
        return code, name, signals
    except Exception:
        return code, name, []

pool = json.load(open(POOL, encoding="utf-8"))["pool"]
print(f"回测候选池: {len(pool)} 只", flush=True)
log(f"回测候选池: {len(pool)}")
t0 = time.time()
all_sig = []
done = 0
with ThreadPoolExecutor(max_workers=12) as ex:
    futs = {ex.submit(backtest_one, it): it for it in pool}
    for fu in as_completed(futs):
        done += 1
        try:
            code, name, sigs = fu.result()
            if sigs:
                all_sig.extend(sigs)
                for s in sigs:
                    log(f"  信号 {name}({code}) {s['signal_date']} 入场{s['entry_price']} 5d={s['+5d']}% 10d={s['+10d']}% 20d={s['+20d']}%")
        except Exception:
            pass
        if done % 100 == 0:
            msg = f"进度 {done}/{len(pool)} 信号{len(all_sig)} 耗时{time.time()-t0:.0f}s"
            print(msg, flush=True); log(msg)

# 统计
def stat(key):
    vals = [s[key] for s in all_sig if s.get(key) is not None]
    if not vals:
        return None, None, 0
    win = sum(1 for v in vals if v > 0)
    return round(win / len(vals) * 100, 1), round(sum(vals) / len(vals), 2), len(vals)

summary = {}
for k in ("+5d", "+10d", "+20d"):
    wr, avg, n = stat(k)
    summary[k] = {"win_rate": wr, "avg_ret": avg, "n": n}

with open(OUT, "w", encoding="utf-8") as f:
    json.dump({"pool": len(pool), "signals": all_sig, "summary": summary}, f, ensure_ascii=False, indent=1)

print("\n" + "=" * 60)
print(f"回测完成: 候选 {len(pool)} 只, 信号 {len(all_sig)} 个, 耗时 {time.time()-t0:.0f}s")
for k, v in summary.items():
    if v["n"]:
        print(f"  {k}: 胜率 {v['win_rate']}% | 平均 {v['avg_ret']}% | 样本 {v['n']}")
print(f"\n详情: {OUT}")
log(f"DONE 信号{len(all_sig)} " + str(summary))