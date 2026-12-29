# -*- coding: utf-8 -*-
"""高白股策略 · 4-6月历史事件回测 v3（加止损模拟 + 大盘环境过滤）

v2 基础：30分验证 + 前视偏差修正（确认日开盘价）+ 去重（10交易日）
v3 新增：
  1. 止损模拟：入场后逐日检查是否跌破底分型低点 → 触发则止损出场，统计真实盈亏比/止损率
  2. 大盘过滤：按信号日沪深300状态分组（无近期卖点 vs 有卖点），对比信号质量

输出：chan_backtest/gaobai_event_backtest_v3.json
"""
import os, sys, json, time
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_provider.tencent_fetcher import TencentFetcher
from src.services.chan_pine_engine import analyze

POOL = r"chan_backtest\gaobai_hist_pool.json"
OUT = r"chan_backtest\gaobai_event_backtest_v3.json"
LOG = r"chan_backtest\gaobai_event_bt_v3.log"
START, END = "2026-04-21", "2026-07-31"
STOP_LOSS_PCT = 0.99   # 止损位 = 底分型低点 × 0.99
open(LOG, "w", encoding="utf-8").close()

def log(m):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(m + "\n")

# ============ 大盘（沪深300）状态表：日期 -> 是否偏空（近期有卖点）============
def build_market_state():
    f = TencentFetcher()
    df = f.get_daily_data("399300", days=300)
    df["date"] = df["date"].astype(str).str[:10]
    dates = df["date"].tolist()
    res = analyze(df, period="day")
    sells = [s for s in res["signals"] if s.kind.endswith("卖")]
    state = {}
    for i, d in enumerate(dates):
        # 近 5 日内有卖点 → 偏空
        bearish = any(0 <= i - s.x <= 5 for s in sells)
        state[d] = "偏空" if bearish else "偏多"
    log(f"大盘状态表: {len(state)} 天（偏空 {sum(1 for v in state.values() if v=='偏空')} 天）")
    return state

def backtest_one(item, mkt_state):
    code, name = item["code"], item["name"]
    f = TencentFetcher()
    try:
        df = f.get_daily_data(code, days=300)
        if df is None or len(df) < 60:
            return code, name, []
        df["date"] = df["date"].astype(str).str[:10]
        dates = df["date"].tolist()
        opens = df["open"].astype(float).tolist()
        lows = df["low"].astype(float).tolist()
        closes = df["close"].astype(float).tolist()
        res = analyze(df, period="day")
        fr = res["fractals"]
        signals = []
        last_x = -999
        for i in range(1, len(fr)):
            a, b = fr[i - 1], fr[i]
            if a.kind != 1 or b.kind != -1 or b.x >= len(dates):
                continue
            if not (START <= dates[b.x] <= END):
                continue
            if b.x - last_x < 10:
                continue
            look_start = max(0, b.x - 60)
            base_low = min(closes[look_start:b.x + 1]) if b.x > look_start else closes[b.x]
            if b.price <= base_low:
                continue
            cx = b.x + 1
            if cx >= len(dates):
                continue
            entry = opens[cx]
            # 30分验证
            try:
                df30 = f.get_minute_data(code, period="m30", count=800)
                if df30 is None or len(df30) < 60:
                    continue
                r30 = analyze(df30, period="m30")
                d30 = df30["date"].astype(str).str[:10].tolist()
                idx30 = next((k for k, dd in enumerate(d30) if dd >= dates[a.x]), None)
                if idx30 is None:
                    continue
                pa = [p for p in r30["pens"] if p.x2 > idx30]
                if len(pa) < 3 or pa[0].dir != -1:
                    continue
                if not [s for s in r30["signals"] if ("背离" in s.kind or "盘背" in s.kind)]:
                    continue
            except Exception:
                continue

            # 止损位 = 底分型低点 × 0.99
            stop = b.price * STOP_LOSS_PCT
            stopped_at = None
            for j in range(cx, min(cx + 21, len(lows))):
                if lows[j] < stop:
                    stopped_at = j
                    break
            # 实际收益：止损则按止损价出场，否则按各持有期收盘价
            def ret_at(n):
                j = cx + n
                if stopped_at is not None and stopped_at <= j:
                    return round((stop - entry) / entry * 100, 2), True
                if j >= len(closes):
                    return None, False
                return round((closes[j] - entry) / entry * 100, 2), False

            r5, s5 = ret_at(5)
            r10, s10 = ret_at(10)
            r20, s20 = ret_at(20)
            signals.append({
                "code": code, "name": name, "signal_date": dates[cx], "entry": round(entry, 2),
                "stop": round(stop, 2), "stopped": stopped_at is not None,
                "mkt": mkt_state.get(dates[cx], "未知"),
                "pens30": len(pa),
                "+5d": r5, "+10d": r10, "+20d": r20,
            })
            last_x = b.x
        return code, name, signals
    except Exception:
        return code, name, []

def main():
    mkt = build_market_state()
    pool = json.load(open(POOL, encoding="utf-8"))["pool"]
    log(f"候选池: {len(pool)}")
    print(f"回测候选池: {len(pool)} 只", flush=True)
    t0 = time.time()
    sigs = []
    done = 0
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(backtest_one, it, mkt): it for it in pool}
        for fu in as_completed(futs):
            done += 1
            try:
                c, n, ss = fu.result()
                sigs.extend(ss)
            except Exception:
                pass
            if done % 100 == 0:
                msg = f"进度 {done}/{len(pool)} 信号{len(sigs)} 耗时{time.time()-t0:.0f}s"
                print(msg, flush=True); log(msg)

    def summarize(rows, label):
        out = {"label": label, "n": len(rows)}
        for k in ("+5d", "+10d", "+20d"):
            vals = [r[k] for r in rows if r.get(k) is not None]
            if vals:
                out[k] = {"win_rate": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1),
                          "avg": round(sum(vals) / len(vals), 2), "n": len(vals)}
        out["stop_rate"] = round(sum(1 for r in rows if r["stopped"]) / len(rows) * 100, 1) if rows else None
        return out

    summary = {
        "overall": summarize(sigs, "全部"),
        "market_bull": summarize([s for s in sigs if s["mkt"] == "偏多"], "大盘偏多"),
        "market_bear": summarize([s for s in sigs if s["mkt"] == "偏空"], "大盘偏空"),
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"signals": sigs, "summary": summary}, f, ensure_ascii=False, indent=1)

    def pr(s):
        print(f"  [{s['label']}] n={s['n']} 止损率{s.get('stop_rate')}%")
        for k in ("+5d", "+10d", "+20d"):
            if k in s:
                print(f"      {k}: 胜率{s[k]['win_rate']}% 平均{s[k]['avg']}% (n={s[k]['n']})")
    print("\n" + "=" * 60)
    print(f"回测完成: 信号 {len(sigs)} 个, 耗时 {time.time()-t0:.0f}s")
    pr(summary["overall"]); pr(summary["market_bull"]); pr(summary["market_bear"])
    print(f"\n详情: {OUT}")

if __name__ == "__main__":
    main()