# -*- coding: utf-8 -*-
"""流动性池扫掠选股（Liquidity Pools Pro [WillyAlgoTrader] v1.3.0 日线复刻）。

2026-12-24 宝哥令接入 AlphaSift 下拉（id: lpp_day）。

判定链（默认参数，与宝哥 TV 装机一致）：
  1. 池构建: ta.pivothigh/pivotlow（右确认2根，左长度=ATR14/ATR50 波动比自适应 4~16，±2 滞后）
  2. 等高/等低点聚类: 容差 = ATR14×0.25，同侧最近活动池合并（level=各次触及均值）
  3. 强度: 触及分(每次+9封顶35) + 新鲜度(35×0.5^(age/150)) + 相对量分(log2 封顶20)，≥25 才出信号
  4. 扫掠: 影线击穿池沿 + 收盘收回 = SWEPT(反转信号)；收在外侧 = BROKEN(真突破，不出信号)
  5. 深度过滤: 0 ~ 1.5×ATR；单仓状态机: 持仓中信号一律 blocked（只报能真正开仓的 confirmed）
  6. Balanced 预设: SL=1.5×ATR，TP=1R/2R/3R，TP1 后保本
  7. 复权: .day 原始价 × 乘法分红复权因子（pytdx xdxr，日缓存），对齐 TV 图表
     Adjust for dividends 口径——2026-12-25 600132 实证：不复权时池位/交易路径与
     TV 系统性分岔（TV 池位 45.70/35.43 需 ×0.9708 复权因子，除权 2026-12-18 派 1.3 元/股）

已知精度极限：池状态从历史逐根累积，与 TV 全历史可能存在路径分歧；
候选名单是候选池，最终以宝哥 TV 图为准（错例逐票 debug 定位分岔根）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

RIGHT, TOLF = 2, 0.25
MAXLOOK, MAXACT, MAXINACT = 200, 40, 30
HALFLIFE, MINSTR, MINDEPTH, MAXDEPTH = 150.0, 25.0, 0.0, 1.5
WARMUP = 50
AVGN = 100
DAILY_BARS = 600          # 拉K根数：warmup + 池累积窗口（路径分歧已声明）
MAX_AGE_BARS = 3          # 新鲜度硬闸：信号确认后超过 3 根K淘汰（扫掠信号时效强）
_FRESH_BONUS = {0: 15.0, 1: 10.0, 2: 5.0, 3: 0.0}

# ── 复权（2026-12-25 600132 实证：宝哥 TV 图=分红复权口径，.day 不复权会系统性分岔）──
_XDXR_CACHE_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "lpp_xdxr_cache.json"))
_XDXR_HOSTS = [("180.153.18.170", 7709), ("119.147.212.81", 7709), ("114.80.63.12", 7709), ("106.14.201.131", 7709)]
_XDXR_API = None
_XDXR_DEAD = ""
_XDXR_CACHE: Optional[Dict[str, Any]] = None


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except Exception:
        return default


def _atr_rma(highs, lows, closes, n: int):
    """Pine ta.atr：TR 的 Wilder RMA（SMA 种子），不足 n 根为 None。"""
    out: List[Optional[float]] = [None] * len(closes)
    trs: List[float] = []
    pc = None
    for i in range(len(closes)):
        h, l = highs[i], lows[i]
        tr = h - l if pc is None else max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
        if i == n - 1:
            out[i] = sum(trs[:n]) / n
        elif i >= n:
            out[i] = out[i - 1] + (trs[i] - out[i - 1]) / n
        pc = closes[i]
    return out


def _sma(vals, n: int):
    out: List[Optional[float]] = [None] * len(vals)
    s = 0.0
    for i, x in enumerate(vals):
        s += x
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


_TDX_VIPDOC = r"C:\new_tdx64\vipdoc"

def _tdx_codes():
    """全市场 .day 文件映射 code6 -> 绝对路径（沪深主板/创业板，剔除 ETF/债券）。"""
    import glob as _glob
    out = {}
    for mkt in ("sh", "sz"):
        for p in _glob.glob(os.path.join(_TDX_VIPDOC, mkt, "lday", mkt + "*.day")):
            base = os.path.basename(p)[:-4]
            c = base[2:]
            if base.startswith("sh") and c.startswith(("600", "601", "603", "605", "688")):
                out[c] = p
            elif base.startswith("sz") and c.startswith(("000", "001", "002", "003", "300", "301")):
                out[c] = p
    return out

def _tdx_day_bars(path: str):
    """读通达信 .day 原始数据：date%08d/开/高/低/收(÷100)/量（不复权；复权由 _apply_qfq_events 统一处理）。"""
    import struct as _struct
    data = open(path, "rb").read()
    n = len(data) // 32
    dts, oo, hh, ll, cc, vv = [], [], [], [], [], []
    for i in range(n):
        b = data[i * 32:(i + 1) * 32]
        dt, a, b2, c3, d4 = _struct.unpack("<IIIII", b[:20])
        v = _struct.unpack("<I", b[20:24])[0]
        dts.append(str(dt)); oo.append(a / 100.0); hh.append(b2 / 100.0)
        ll.append(c3 / 100.0); cc.append(d4 / 100.0); vv.append(float(v))
    return dts, oo, hh, ll, cc, vv

def _xdxr_load_cache():
    """xdxr 事件日缓存（code → {updated, events}）。"""
    global _XDXR_CACHE
    if _XDXR_CACHE is None:
        try:
            with open(_XDXR_CACHE_PATH, "r", encoding="utf-8") as f:
                _XDXR_CACHE = json.load(f)
        except Exception:
            _XDXR_CACHE = {}
    return _XDXR_CACHE

def _xdxr_save_cache():
    try:
        os.makedirs(os.path.dirname(_XDXR_CACHE_PATH), exist_ok=True)
        with open(_XDXR_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_XDXR_CACHE or {}, f, ensure_ascii=False)
    except Exception:
        logger.debug("lpp xdxr cache save failed", exc_info=True)

def _xdxr_api():
    """惰性单连接 pytdx；失败置当日死标记（跨天自动重试）。"""
    global _XDXR_API, _XDXR_DEAD
    if _XDXR_DEAD == time.strftime("%Y%m%d"):
        return None
    if _XDXR_API is not None:
        return _XDXR_API
    try:
        from pytdx.hq import TdxHq_API
        for ip, port in _XDXR_HOSTS:
            try:
                api = TdxHq_API()
                if api.connect(ip, port, time_out=3):
                    _XDXR_API = api
                    return api
            except Exception:
                continue
    except Exception:
        pass
    _XDXR_DEAD = time.strftime("%Y%m%d")
    return None

def _xdxr_fetch(code, market, today):
    """category=1 除权事件（日缓存，失败回退旧缓存）。返回 [(date8, div_ps, s_rate, p_rate, pg_price)]。"""
    global _XDXR_API, _XDXR_DEAD
    cache = _xdxr_load_cache()
    ent = cache.get(code)
    if ent and ent.get("updated") == today:
        return [list(e) for e in ent.get("events", [])]
    stale = [list(e) for e in (ent or {}).get("events", [])]
    api = _xdxr_api()
    if api is None:
        return stale
    try:
        rows = api.get_xdxr_info(0 if market == "sz" else 1, code) or []
    except Exception:
        _XDXR_API = None
        _XDXR_DEAD = time.strftime("%Y%m%d")
        return stale
    ev = []
    for r in rows:
        try:
            if r.get("category") != 1:
                continue
            div = float(r.get("fenhong") or 0.0)
            sg = float(r.get("songzhuangu") or 0.0)
            pg = float(r.get("peigu") or 0.0)
            pgp = float(r.get("peigujia") or 0.0)
            if div <= 0 and sg <= 0 and pg <= 0:
                continue
            ev.append(["%04d%02d%02d" % (r.get("year", 0), r.get("month", 0), r.get("day", 0)),
                       div / 10.0, sg / 10.0, pg / 10.0, pgp])
        except Exception:
            continue
    ev.sort(key=lambda x: x[0])
    cache[code] = {"updated": today, "events": ev}
    return ev

def _apply_qfq_events(dts, o, h, l, c, events):
    """乘法前复权：分红/送转/配股等比调整（对齐 TV Adjust for dividends）。返回 (o,h,l,c)。"""
    import numpy as _np
    n = len(dts)
    fac = _np.ones(n)
    applied = False
    for d8, div_ps, s, p, pgp in events:
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi) // 2
            if str(dts[mid]) < d8:
                lo = mid + 1
            else:
                hi = mid
        idx = lo
        if idx <= 0 or idx > n - 1:
            continue
        prev = float(c[idx - 1])
        if prev <= 0:
            continue
        f = ((prev - div_ps + p * pgp) / (1.0 + s + p)) / prev
        if not (0.3 < f < 1.5):
            continue
        fac[:idx] *= f
        applied = True
    if not applied:
        return o, h, l, c
    return ((_np.asarray(o, dtype=float) * fac).tolist(), (_np.asarray(h, dtype=float) * fac).tolist(),
            (_np.asarray(l, dtype=float) * fac).tolist(), (_np.asarray(c, dtype=float) * fac).tolist())

def lpp_signals(df, want_side: str = "L") -> List[Dict[str, Any]]:
    """对单只票跑 Liquidity Pools Pro 状态机，返回 confirmed 信号列表。

    df 需含 date/open/high/low/close/volume 列（TencentFetcher 标准列）。
    want_side: 'L'=只留 Long（SSL 扫掠），'S'=只留 Short，'both' 都留。
    每条信号: {bars_ago, side, level, top, bot, touch, strength, depth_atr,
               signal_date, last_date, close, sl, tp1, tp2, tp3}
    """
    dts = [str(x)[:10] for x in df["date"].tolist()]
    H = [float(x) for x in df["high"].tolist()]
    L = [float(x) for x in df["low"].tolist()]
    C = [float(x) for x in df["close"].tolist()]
    O = [float(x) for x in df["open"].tolist()]
    V = [float(x) for x in df["volume"].tolist()]
    n = len(C)
    if n < AVGN + WARMUP:
        return []

    tr = [0.0] * n
    tr[0] = H[0] - L[0]
    for i in range(1, n):
        tr[i] = max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1]))
    atrf = _atr_rma(H, L, C, 14)
    atsl = _atr_rma(H, L, C, 50)
    avl = _sma(V, AVGN)

    stable = 10
    pools: List[List[Any]] = []   # [level, top, bot, lastTouch, tc, cumVol, volBars, isHigh, state, sweptAt]
    sigs: List[Dict[str, Any]] = []
    pdir = 0
    sl_v = tp1_v = tp2_v = tp3_v = None
    pentry = 0.0
    be_on = False

    for i in range(n):
        af = atrf[i] or 0.0
        asr = atsl[i] or 0.0
        tol = af * TOLF
        vr = af / asr if asr > 0 else 1.0
        raw = int(math.floor(min(16.0, max(4.0, 10.0 / max(0.5, vr))) + 0.5))
        if abs(raw - stable) >= 2:
            stable = raw
        left_len = stable

        if i >= WARMUP:
            pidx = i - RIGHT
            pv = V[pidx] if pidx >= 0 else 0.0
            if pidx - left_len >= 0:
                for is_high, px in ((1, H[pidx]), (0, L[pidx])):
                    cent = px
                    ok = True
                    for j in range(pidx - left_len, pidx):
                        if (H[j] >= cent) if is_high else (L[j] <= cent):
                            ok = False
                            break
                    if ok:
                        for j in range(pidx + 1, pidx + RIGHT + 1):
                            if (H[j] >= cent) if is_high else (L[j] <= cent):
                                ok = False
                                break
                    if not ok:
                        continue
                    mi, bd = -1, 1e18
                    for idx, p in enumerate(pools):
                        if p[8] == 0 and p[7] == is_high and i - p[3] <= MAXLOOK:
                            d = abs(cent - p[0])
                            if d <= tol and d < bd:
                                bd, mi = d, idx
                    if mi >= 0:
                        p = pools[mi]
                        counted = (pv > 0 and pidx >= WARMUP and pidx > p[3]
                                   and H[pidx] >= p[2] and L[pidx] <= p[1])
                        nl = (p[0] * p[4] + cent) / (p[4] + 1)
                        p[0], p[1], p[2], p[3], p[4] = nl, nl + tol / 2, nl - tol / 2, pidx, p[4] + 1
                        if not counted and pv > 0:
                            p[5] += pv
                            p[6] += 1
                    else:
                        pools.append([cent, cent + tol / 2, cent - tol / 2, pidx, 1,
                                      pv if pv > 0 else 0.0, 1 if pv > 0 else 0, is_high, 0, 0])

            bv = V[i]
            if bv > 0:
                for p in pools:
                    if p[8] == 0 and i > p[3] and H[i] >= p[2] and L[i] <= p[1]:
                        p[5] += bv
                        p[6] += 1

            raw_b = raw_s = False
            bs_b = bs_s = 0.0
            info_b = info_s = None
            av = avl[i]
            for p in pools:
                if p[8] == 0 and i >= p[3] + RIGHT + 1:
                    age = i - p[3]
                    tp_pts = min(35.0, (p[4] - 1) * 9.0)
                    rec = 35.0 * (0.5 ** (age / HALFLIFE))
                    vp = 0.0
                    if p[6] > 0 and av is not None and av > 0:
                        rel = (p[5] / p[6]) / av
                        vp = min(20.0, max(0.0, math.log(max(1.0, rel), 2) * 12.0))
                    s = min(100.0, max(0.0, tp_pts + rec + vp))
                    if p[7] == 1:
                        wick = H[i] > p[1]
                        back = C[i] < p[0]
                        depth = (H[i] - p[1]) / af if af > 0 else 0.0
                    else:
                        wick = L[i] < p[2]
                        back = C[i] > p[0]
                        depth = (p[2] - L[i]) / af if af > 0 else 0.0
                    if wick:
                        p[9] = i
                        p[8] = 1 if back else 2
                        if back and MINDEPTH <= depth <= MAXDEPTH and p[4] >= 1 and s >= MINSTR:
                            if p[7] == 0:
                                if not raw_b or s > bs_b:
                                    bs_b, info_b = s, (i, "L", p[0], p[1], p[2], p[4], s, depth)
                                raw_b = True
                            else:
                                if not raw_s or s > bs_s:
                                    bs_s, info_s = s, (i, "S", p[0], p[1], p[2], p[4], s, depth)
                                raw_s = True

            # ---- Section 18: 仓位锁 + 同 bar 仲裁 + 开仓/Balance 风控 ----
            bwc_l = pdir == 1 and sl_v is not None and (L[i] <= sl_v or H[i] >= tp3_v)
            bwc_s = pdir == -1 and sl_v is not None and (H[i] >= sl_v or L[i] <= tp3_v)
            pos_active = pdir != 0 and not bwc_l and not bwc_s
            pick_b = raw_b and ((not raw_s) or bs_b > bs_s)
            pick_s = raw_s and ((not raw_b) or bs_s > bs_b)
            conf_b = pick_b and not pos_active
            conf_s = pick_s and not pos_active
            just_opened = False
            if conf_b or conf_s:
                sgn = 1.0 if conf_b else -1.0
                sd = af * 1.5
                pentry = C[i]
                pdir = 1 if conf_b else -1
                sl_v = pentry - sgn * sd
                tp1_v = pentry + sgn * sd
                tp2_v = pentry + sgn * 2 * sd
                tp3_v = pentry + sgn * 3 * sd
                be_on = False
                just_opened = True
                info = info_b if conf_b else info_s
                if info is not None:
                    ii, side, level, top, bot, tc, s, depth = info
                    sigs.append({
                        "idx": ii, "bars_ago": n - 1 - ii, "side": side,
                        "level": round(level, 3), "top": round(top, 3), "bot": round(bot, 3),
                        "touch": tc, "strength": round(s), "depth_atr": round(depth, 2),
                        "signal_date": dts[ii], "last_date": dts[-1],
                        "close": round(C[i], 3),
                        "sl": round(pentry - sgn * sd, 3),
                        "tp1": round(pentry + sgn * sd, 3),
                        "tp2": round(pentry + sgn * 2 * sd, 3),
                        "tp3": round(pentry + sgn * 3 * sd, 3),
                    })
            if pdir != 0 and not just_opened:
                sl_hit = L[i] <= sl_v if pdir == 1 else H[i] >= sl_v
                tp1_hit = H[i] >= tp1_v if pdir == 1 else L[i] <= tp1_v
                tp3_hit = H[i] >= tp3_v if pdir == 1 else L[i] <= tp3_v
                if tp1_hit and not be_on and not sl_hit:
                    sl_v = pentry
                    be_on = True
                if sl_hit or tp3_hit:
                    pdir = 0
                    sl_v = tp1_v = tp2_v = tp3_v = None
                    be_on = False

    want = ["L", "S"] if want_side == "both" else [want_side]
    return [s for s in sigs if s["side"] in want and s["bars_ago"] <= MAX_AGE_BARS]


def screen_lpp(*, market: str = "cn", max_results: int = 20,
               max_universe: Optional[int] = None, max_workers: Optional[int] = None,
               progress: Optional[Any] = None) -> Dict[str, Any]:
    """流动性池扫掠策略主流程（AlphaSift 'lpp_day' 策略，日线 Long Entry）。"""
    from alphasift.config import Config as AConfig
    from alphasift.filter import apply_hard_filters
    from alphasift.normalize import normalize_code
    from alphasift.snapshot import fetch_snapshot_with_fallback
    from alphasift.strategy import load_all_strategies

    if market != "cn":
        raise ValueError("流动性池扫掠策略当前仅支持 A 股（market='cn'）。")
    _strategy_id = "lpp_day"
    t0 = time.time()

    max_universe = _env_int("LPP_MAX_UNIVERSE", 0) if max_universe is None else max_universe
    max_workers = max_workers or _env_int("LPP_MAX_WORKERS", 12)

    aconfig = AConfig.from_env()
    strategies = load_all_strategies(aconfig.strategies_dir)
    strat = strategies.get("chanlun")  # 复用 chanlun.yaml 的 hard_filters
    if strat is None:
        raise RuntimeError("chanlun 策略未注册，无法复用 hard_filters")
    filters = strat.screening.hard_filters

    warnings: List[str] = []
    source_errors: List[str] = []
    snapshot_df = fetch_snapshot_with_fallback(
        aconfig.snapshot_source_priority,
        required_columns=getattr(__import__("src.services.chan_pine_screen", fromlist=["_required_snapshot_columns"]),
                                 "_required_snapshot_columns")(filters),
        fallback_snapshot_path=aconfig.fallback_snapshot_path,
        fallback_max_age_hours=aconfig.snapshot_fallback_max_age_hours,
        market=market,
    )
    snapshot_count = int(len(snapshot_df)) if snapshot_df is not None else 0
    if snapshot_count == 0:
        return _build_result(strategy=_strategy_id, max_results=max_results, snapshot_count=0,
                             after_filter_count=0, processed_count=0, candidates=[],
                             warnings=["快照为空"], source_errors=source_errors)

    df = apply_hard_filters(snapshot_df, filters)
    if "code" in df.columns:
        _c = df["code"].astype(str).str.replace(r"\D", "", regex=True)
        df = df[~_c.str.startswith(("688", "920"))].reset_index(drop=True)
    after_filter_count = int(len(df))
    if df.empty:
        return _build_result(strategy=_strategy_id, max_results=max_results, snapshot_count=snapshot_count,
                             after_filter_count=0, processed_count=0, candidates=[],
                             warnings=["hard_filters 后无候选"], source_errors=source_errors)
    if "turnover_rate" in df.columns:
        df = df.sort_values("turnover_rate", ascending=False).reset_index(drop=True)
    elif "amount" in df.columns:
        df = df.sort_values("amount", ascending=False).reset_index(drop=True)
    if max_universe and max_universe > 0:
        df = df.head(max_universe).reset_index(drop=True)

    tdx_map = _tdx_codes()
    if "code" in df.columns:
        _cc = df["code"].astype(str).str.replace(r"\D", "", regex=True)
        df = df[_cc.isin(tdx_map.keys())].reset_index(drop=True)
    universe = df
    # 2026-12-25 复权接入：为 universe 逐票准备乘法复权因子（pytdx xdxr，日缓存）
    _today = time.strftime("%Y%m%d")
    qfq_map: Dict[str, List[List[float]]] = {}
    for _r in universe.itertuples(index=False):
        _c6 = "".join(ch for ch in str(getattr(_r, "code", "")) if ch.isdigit())
        _p = tdx_map.get(_c6)
        if _p:
            qfq_map[_c6] = _xdxr_fetch(_c6, os.path.basename(_p)[:2], _today)
    _xdxr_save_cache()
    if _XDXR_DEAD == _today:
        warnings.append("⚠ pytdx xdxr 不可用，本轮按不复权计算（池位/信号可能与 TV 复权口径分岔）")
    processed = 0
    fetch_errors = 0
    hits: List[Dict[str, Any]] = []
    blocked_cnt = {"raw_long": 0, "raw_short": 0}

    def _process_row(code: str, name: str, path: str) -> Optional[Dict[str, Any]]:
        try:
            dts, o, h, l, c, v = _tdx_day_bars(path)
            if dts is None or len(dts) < AVGN + 10:
                return None
            _ev = qfq_map.get(code)
            if _ev:
                o, h, l, c = _apply_qfq_events(dts, o, h, l, c, _ev)
            # 涨跌幅本地兑底：快照缺失时用末两根收盘（复权口径，除权日也正确）
            _chg = (c[-1] / c[-2] - 1.0) * 100.0 if c[-2] else None
            df1 = pd.DataFrame({"date": dts, "open": o, "high": h, "low": l, "close": c, "volume": v})
            sigs = lpp_signals(df1, want_side="L")
            if not sigs:
                return None
            fresh = sigs[-1]  # 最近一根确认的信号（lpp_signals 已按 bars_ago≤MAX_AGE_BARS 过滤）
            row = universe[universe["code"].astype(str).str.replace(r"\D", "", regex=True) == code]
            return {
                "code": code, "name": name,
                "signal": "Long Entry", "bars_ago": fresh["bars_ago"],
                "signal_date": fresh["signal_date"], "last_date": fresh["last_date"],
                "price": float(fresh["close"]),
                "change_pct": round(_chg, 2) if _chg is not None else None,
                "pool_level": fresh["level"], "pool_touch": fresh["touch"],
                "pool_strength": fresh["strength"], "sweep_depth_atr": fresh["depth_atr"],
                "sl": fresh["sl"], "tp1": fresh["tp1"], "tp2": fresh["tp2"], "tp3": fresh["tp3"],
                "score": round(fresh["strength"] + _FRESH_BONUS.get(fresh["bars_ago"], 0.0), 1),
                "screen_score": fresh["strength"],
                "factor_scores": {"pool_strength": fresh["strength"],
                                  "freshness": _FRESH_BONUS.get(fresh["bars_ago"], 0.0),
                                  "sweep_depth_atr": fresh["depth_atr"]},
                "reason": ("流动性池扫掠Long: SSL池@%.2f(触%d次/强度%d) 被影线击穿后收盘收回(深度%.2f×ATR)，"
                           "收盘确认反转；SL=%.2f(1.5×ATR)，TP1/2/3=%.2f/%.2f/%.2f(1/2/3R)；信号日 %s"
                           % (fresh["level"], fresh["touch"], fresh["strength"], fresh["depth_atr"],
                              fresh["sl"], fresh["tp1"], fresh["tp2"], fresh["tp3"], fresh["signal_date"])),
                "_row": row.iloc[0].to_dict() if not row.empty else {},
            }
        except Exception as exc:  # noqa: BLE001 - 单票失败不阻塞全市场
            logger.debug("lpp_screen %s 失败: %s", code, exc)
            return {"__error__": f"{code}: {exc}"}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for _, r in universe.iterrows():
            code6 = str(r.get("code", ""))
            code6 = "".join(ch for ch in code6 if ch.isdigit())
            path = tdx_map.get(code6)
            if path is None:
                continue
            name = str(r.get("name", "") or code6)
            futures[pool.submit(_process_row, code6, name, path)] = code6
        for fu in as_completed(futures):
            processed += 1
            try:
                res = fu.result()
            except Exception:
                fetch_errors += 1
                continue
            if res is None:
                continue
            if isinstance(res, dict) and "__error__" in res:
                fetch_errors += 1
                source_errors.append(str(res["__error__"])[:160])
                continue
            hits.append(res)

    hits.sort(key=lambda h: (h.get("bars_ago", 99), -(h.get("score") or 0)))
    picked = hits[:max_results]
    for idx, p in enumerate(picked):
        p.setdefault("rank", idx + 1)
        row = p.pop("_row", None) or {}
        if p.get("change_pct") is None and row:
            p["change_pct"] = row.get("change_pct")
        if row:
            p.setdefault("amount", row.get("amount"))
            p.setdefault("industry", row.get("industry"))

    warnings.append("🎯 过滤漏斗：候选池 %d → 硬筛 %d → 全市场逐票K线 %d(失败 %d) → confirmed Long 命中 %d → 新鲜度≤%d根保留后输出 %d"
                    % (snapshot_count, after_filter_count, processed, fetch_errors, len(hits), MAX_AGE_BARS, len(picked)))
    warnings.append("⏱ 数据说明：K线=本地通达信 .day 全历史×乘法分红复权（对齐 TV Adjust for dividends；pytdx xdxr 日缓存），信号按收盘确认口径复刻 TV "
                    "Liquidity Pools Pro v1.3.0 默认参数；池状态与 TV 全历史可能存在路径分歧，以 TV 图终审")
    warnings.append("🗂 K线源：本地通达信vipdoc .day（乘法分红复权对齐 TV；除权事件源=pytdx xdxr 日缓存）；各候选 last_date=数据末根，盘后下载后重跑即更新")

    return _build_result(strategy=_strategy_id, max_results=max_results, snapshot_count=snapshot_count,
                         after_filter_count=after_filter_count, processed_count=processed,
                         candidates=picked, warnings=warnings, source_errors=source_errors,
                         hit_count=len(hits))


def _build_result(*, strategy: str, max_results: int, snapshot_count: int,
                  after_filter_count: int, processed_count: int, candidates: List[Dict[str, Any]],
                  warnings: List[str], source_errors: List[str],
                  hit_count: Optional[int] = None) -> Dict[str, Any]:
    return {
        "source": "dsa_lpp",
        "contract_version": "1",
        "run_id": "%s_%d" % (strategy, int(time.time())),
        "strategy": strategy,
        "market": "cn",
        "snapshot_count": snapshot_count,
        "after_filter_count": after_filter_count,
        "processed_count": processed_count,
        "candidate_count": len(candidates),
        "candidates": candidates,
        "warnings": warnings,
        "source_errors": source_errors,
        "lpp": {"hit_count": hit_count if hit_count is not None else len(candidates)},
    }
