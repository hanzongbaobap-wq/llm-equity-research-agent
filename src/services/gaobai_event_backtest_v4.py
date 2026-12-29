# -*- coding: utf-8 -*-
"""gaobai_event_backtest_v4：修正 pens30 截止日 + 只认底部背离（2026-09-18）

回答宝哥的问题：日线出三买的票，当时 30 分各跌了几笔、对应什么买点、战绩如何。
修正 v1/v3 两处脏数据：
  ① 笔数只统计【顶分型 → 底分型确认日】窗口内的 30 分笔（不再数到回测日）
  ② 背离只认窗口内【底背离/底盘背】，并标注是否落在最后一笔下跌内（尾部背驰=真一买）
数据：腾讯 mkline 640 根 30分（≈2026-05-29 起）→ 事件窗口限定 6月初之后。
输出：chan_backtest/gaobai_v4_events.json + 控制台聚合表
"""
import io, sys, json, time, urllib.request, logging
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8')
logging.disable(logging.WARNING)  # 静默 fetcher 滞后告警(stderr)，避免 PowerShell 误判进程崩溃
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import os
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from data_provider.tencent_fetcher import TencentFetcher
from src.services.chan_pine_engine import analyze

POOL = r"chan_backtest\gaobai_hist_pool.json"
OUT = r"chan_backtest\gaobai_v4_events.json"
M30_WINDOW_START = "2026-05-29"   # 腾讯640根30分的实际起点
TOP_MIN_DATE = "2026-06-03"       # 顶分型不得早于此（需留前几天30分做顶前对照）
LOGN = 0

def log(m):
    global LOGN
    LOGN += 1
    if LOGN <= 6:
        print(m, flush=True)

HDR = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}

def qq_mkline(sym, count=640):
    url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=%s,m30,,%d&_var=m30_today" % (sym, count)
    req = urllib.request.Request(url, headers=HDR)
    txt = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
    js = json.loads(txt.split("=", 1)[1])
    d = js["data"].get(sym) or {}
    return d.get("m30") or []

def calibrate_sym(fetcher, code):
    """用 fetcher 已知格式的最后若干根校准 qq 行字段顺序。返回 (sym, close_idx, open_idx, high_idx, low_idx)。"""
    sym = ("sh" if code[0] in "69" else "sz") + code
    ref = fetcher.get_minute_data(code, period="m30", count=120)
    if ref is None or len(ref) < 30:
        return None, None
    mine = qq_mkline(sym, 320)
    # 取两边共同的时间戳做对齐
    ref_dt = ref["date"].astype(str).str[:16].str.replace("-", "").str.replace(" ", "").tolist()
    ref_dt = [d[:-2] + ":" + d[-2:] if False else d for d in ref_dt]
    ref_map = {d: i for i, d in enumerate(ref_dt)}
    best, best_err = None, 1e18
    if mine:
        ts = [int(str(r[0])) for r in mine]
        def fmt(t):
            s = str(t)
            return "%s-%s-%s %s:%s" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12])
        mine_pairs = [(fmt, row) for fmt, row in zip([fmt(int(r[0])) for r in mine], mine)]
        common_keys = set(ref_map) & set(fmt for fmt, _ in mine_pairs)
        if len(common_keys) >= 20:
            import itertools
            rows_by_key = {fmt: row for fmt, row in mine_pairs}
            for perm in itertools.permutations(range(1, 5)):
                err = 0.0
                for k in list(common_keys)[:: max(1, len(common_keys) // 30)]:
                    rv = ref.iloc[ref_map[k]]
                    for col, idx in zip(("open", "close", "high", "low"), perm):
                        err += abs(float(rv[col]) - float(rows_by_key[k][idx]))
                if err < best_err:
                    best_err, best = err, perm
    if best is None or best_err > 5.0:
        return sym, None
    return sym, best  # perm: (open_i, close_i, high_i, low_i)

def build_m30_df(raw, perm=None):
    """腾讯 mkline 行 = [时间(yyyyMMddHHmm), 开, 收, 高, 低, ...]（列序 3 只票×80根全命中验证）"""
    import pandas as pd
    recs = []
    oi, ci, hi, li = (1, 2, 3, 4) if perm is None else perm
    for r in raw:
        s = str(r[0])
        dt = "%s-%s-%s %s:%s" % (s[:4], s[4:6], s[6:8], s[8:10], s[10:12])
        recs.append({"date": dt, "open": float(r[oi]), "close": float(r[ci]),
                     "high": float(r[hi]), "low": float(r[li])})
    return pd.DataFrame(recs)

def main():
    pool = json.load(open(POOL, encoding="utf-8"))["pool"]
    print("池：%d 只，开跑" % len(pool), flush=True)
    fetcher = TencentFetcher()
    # ---- 第一步：日线三买事件（结果先落盘，允许断点续跑）----
    ev_file = r"chan_backtest\gaobai_v4_events1.json"
    events = []
    if os.path.exists(ev_file):
        events = json.load(open(ev_file, encoding="utf-8"))
        print("缓存第一步事件：%d 个" % len(events), flush=True)
    else:
        for i, item in enumerate(pool):
            n_skip_data = 0
            code, name = item["code"], item["name"]
            try:
                df = fetcher.get_daily_data(code, days=300)
                if df is None or len(df) < 60:
                    continue
                df["date"] = df["date"].astype(str).str[:10]
                dates = df["date"].tolist()
                opens = df["open"].astype(float).tolist()
                resd = analyze(df, period="day")
                centers = resd.get("centers", [])
                fr = resd.get("fractals", [])
                last_ev_bottom = -999
                for bi in range(1, len(fr)):
                    b = fr[bi]
                    if b.kind != -1:
                        continue
                    tops = [a for a in fr[:bi] if a.kind == 1 and a.x < b.x]
                    if not tops:
                        continue
                    a = tops[-1]
                    top_date, bot_date = dates[a.x], dates[b.x]
                    if bot_date < M30_WINDOW_START or top_date < TOP_MIN_DATE:
                        continue
                    cx = b.x + 1
                    if cx >= len(dates):
                        continue  # 底分型太近，未确认
                    rc = [c for c in centers if c.rightX <= a.x]
                    if not rc:
                        continue
                    zg = float(rc[-1].zg)
                    if float(b.price) <= zg:
                        continue  # 非三买
                    if b.x - last_ev_bottom < 10:
                        continue  # 同股10日内去重
                    last_ev_bottom = b.x
                    events.append({"code": code, "name": name, "top_date": top_date,
                                   "bot_date": bot_date, "confirm_date": dates[cx],
                                   "confirm_x": cx, "entry": opens[cx], "bot_low": float(b.price)})
            except Exception as e:
                log("[E] %s %s %s" % (code, name, str(e)[:60]))
                continue
            time.sleep(0.2)
            if i % 50 == 0:
                json.dump(events, open(ev_file, "w", encoding="utf-8"), ensure_ascii=False)
        json.dump(events, open(ev_file, "w", encoding="utf-8"), ensure_ascii=False)
    print("日线三买事件（6/3后）：", len(events), flush=True)
    t0 = time.time()
    n_skip_m30 = 0
    # 第二遍：腾讯 640 根 30 分（列序固定，无需逐只校准），按 sym 缓存复用
    m30_cache = {}
    for ei, ev in enumerate(events):
        if "skip" in ev or "pens" in ev:
            continue
        code = ev["code"]
        sym = ("sh" if code[0] in "69" else "sz") + code
        try:
            if sym not in m30_cache:
                m30_cache[sym] = build_m30_df(qq_mkline(sym))
                time.sleep(0.2)
            df30 = m30_cache[sym]
            d30 = df30["date"].str[:10].tolist()
            if d30[0] > ev["top_date"]:
                raise ValueError("30分未覆盖顶分型")
            it = next(k for k, d in enumerate(d30) if d >= ev["top_date"])
            ie = max(k for k, d in enumerate(d30) if d < ev["confirm_date"])
            r30 = analyze(df30, period="m30")
            pens = [p for p in r30.get("pens", []) if p.x1 >= it and p.x2 <= ie + 0]
            if not pens:
                pens = [p for p in r30.get("pens", []) if p.x2 > it and p.x2 <= ie]
            nd = [p for p in pens if p.dir == -1]
            seg = len(pens) >= 3 and pens[0].dir == -1
            down_x1 = [p.x1 for p in nd]
            tail_from = down_x1[-1] if down_x1 else None
            bdiv = [s for s in r30.get("signals", []) if s.kind in ("底背离", "底盘背")
                    and it <= int(s.x) <= ie]
            div_tail = bool(bdiv) and tail_from is not None and int(bdiv[-1].x) >= tail_from
            ev.update({"pens": len(pens), "down_pens": len(nd), "segmented": bool(seg),
                       "div_bottom": bdiv[-1].kind if bdiv else "", "div_tail": div_tail})
            # 前向收益
            closes = fetcher.get_daily_data(code, days=300)
            closes["date"] = closes["date"].astype(str).str[:10]
            cl = closes["close"].astype(float).tolist()
            dl = closes["date"].tolist()
            j0 = dl.index(ev["confirm_date"])
            for n in (5, 10, 20):
                j = j0 + n
                ev["+%dd" % n] = round((cl[j] - ev["entry"]) / ev["entry"] * 100, 2) if j < len(cl) else None
            # 止损（模拟当日盘中，粗粒度：此后某日 low < bot_low*0.99 则记停损，且先于收益结算日用该日近似）
            lows = closes["low"].astype(float).tolist()
            stop_lv = ev["bot_low"] * 0.99
            stopped = False
            for j in range(j0 + 1, min(j0 + 21, len(dl))):
                if lows[j] < stop_lv:
                    stopped = True
                    break
            ev["stopped"] = stopped
        except Exception as e:
            ev["skip"] = str(e)[:40]
    done = [e for e in events if "skip" not in e]

    def agg(ss):
        out = {}
        for k in ("+5d", "+10d", "+20d"):
            vals = [s[k] for s in ss if s.get(k) is not None]
            out[k] = (round(sum(1 for v in vals if v > 0) / len(vals) * 100),
                      round(sum(vals) / len(vals), 2), len(vals)) if vals else (0, 0.0, 0)
        out["stop%"] = round(sum(1 for s in ss if s.get("stopped")) / len(ss) * 100) if ss else 0
        return out

    groups = {
        "①成段+尾部底背(真一买)": [e for e in done if e["segmented"] and e["div_tail"]],
        "②成段无尾部底背": [e for e in done if e["segmented"] and not e["div_tail"]],
        "③跌1笔": [e for e in done if e["pens"] == 1],
        "④跌2笔(回抽中)": [e for e in done if e["pens"] == 2],
        "⑤其他(首笔非下行等)": [e for e in done if e["pens"] >= 3 and not (e["segmented"])],
    }
    summary = {}
    print("\n=== 30分笔数 × 买点 × 战绩（事件截止底分型确认日） ===")
    for g, ss in groups.items():
        if not ss:
            summary[g] = {"n": 0}
            print("%s  n=0" % g)
            continue
        a = agg(ss)
        dc = {}
        for e in ss:
            k = e["div_bottom"] or "无"
            dc[k] = dc.get(k, 0) + 1
        print("%s n=%3d | +5d %3d%%/%+.1f%% | +10d %3d%%/%+.1f%% | +20d %3d%%/%+.1f%% | 止损%2d%%" % (
            g, len(ss), a["+5d"][0], a["+5d"][1], a["+10d"][0], a["+10d"][1], a["+20d"][0], a["+20d"][1], a["stop%"]))
        summary[g] = {"n": len(ss), "stats": a}
    json.dump({"window": M30_WINDOW_START, "events_total": len(events), "usable": len(done),
               "skipped_daily": n_skip_data, "skipped_m30": n_skip_m30,
               "summary": summary, "events": done},
              open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("详情 → %s  耗时 %.0fs" % (OUT, time.time() - t0))

if __name__ == "__main__":
    main()