# -*- coding: utf-8 -*-
"""缠论 Pine 复刻选股引擎 — 'chanpine_*' 策略实现（DSA 侧）。

与 chanlun_screen.py 平行，但计算核心换成 chan_pine_engine（TradingView
缠论结构标注工具 Preview v0.4 的 1:1 Python 复刻）。保证：本引擎选出的
股票，在 TradingView 加载原脚本能看到同样的信号。

数据流：
    全市场快照 → hard_filters（复用 chanlun.yaml）→ 成交额 Top N
      → 逐只按周期拉K线（week/day/m30）→ ChanPineEngine 分析
      → 过滤出有"新鲜买点信号"的股票（一买/二买/三买，backup 背驰加分）
      → 排序输出

周期 → 策略 id：chanpine_week / chanpine_day / chanpine_m30
"""
from __future__ import annotations

import logging
import json
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.services.chan_pine_engine import analyze  # noqa: E402
def _env_int(name: str, default: int) -> int:
    """【2026-11-25 三方对齐清理】原自 chanlun_screen 导入；chan.py 体系退役后本地实现。"""
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _required_snapshot_columns(filters: Any) -> List[str]:
    """【2026-11-25 三方对齐清理】与 alphasift.pipeline._required_snapshot_columns 等价（本地兑底实现）。"""
    columns: List[str] = []
    if filters.exclude_st:
        columns.append("name")
    if filters.amount_min is not None:
        columns.append("amount")
    if filters.price_min is not None or filters.price_max is not None:
        columns.append("price")
    if filters.market_cap_min is not None or filters.market_cap_max is not None:
        columns.append("total_mv")
    if filters.pe_ttm_min is not None or filters.pe_ttm_max is not None:
        columns.append("pe_ratio")
    if filters.pb_min is not None or filters.pb_max is not None:
        columns.append("pb_ratio")
    if filters.volume_ratio_min is not None:
        columns.append("volume_ratio")
    if filters.turnover_rate_min is not None:
        columns.append("turnover_rate")
    if filters.change_pct_min is not None or filters.change_pct_max is not None:
        columns.append("change_pct")
    return list(dict.fromkeys(columns))

BUY_SIGNAL_RANK = {"二买": 3, "一买": 1, "三买": 1}  # 买点优先级（2026-09-25 十二轮定稿：二买为王）

# ==================== 热点题材（theme_heat，2026-09-11 接入所有 Pine 策略） ====================
_HOTSPOT_MAP_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def load_hotspot_map() -> Dict[str, Dict[str, Any]]:
    """读取 DSA hotspot 缓存 → {股票代码: {topic, heat_score, state, stage, role}}。

    2026-09-11 新增：题材热度接入所有 Pine 缠论策略（chanpine/gaobai）。
    """
    global _HOTSPOT_MAP_CACHE
    if _HOTSPOT_MAP_CACHE is not None:
        return _HOTSPOT_MAP_CACHE
    mapping: Dict[str, Dict[str, Any]] = {}
    path = os.path.join(_PROJECT_ROOT, "data", "alphasift", "hotspots.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        hotspots = data.get("hotspots") or data.get("payload") or []
        for hs in hotspots:
            topic = hs.get("topic") or hs.get("name") or ""
            heat = hs.get("heat_score")
            for st in (hs.get("leader_stocks") or []):
                code = str(st.get("code", "")).zfill(6)
                if not code:
                    continue
                prev = mapping.get(code)
                if prev is None or (heat or 0) > (prev.get("heat_score") or 0):
                    mapping[code] = {
                        "topic": topic,
                        "heat_score": heat,
                        "state": hs.get("state") or "",
                        "stage": hs.get("stage") or "",
                        "role": st.get("role") or "",
                    }
    except Exception as exc:  # noqa: BLE001
        logger.warning("hotspot 缓存读取失败: %s", exc)
    _HOTSPOT_MAP_CACHE = mapping
    return mapping
# 2026-09-09 20:48 宝哥指正：不用硬性根数窗口（信号可能隔几天才启动），
# 改为 chanlun 同款打分：类型分档衰减（一买衰减慢能放久）+ 涨幅偏离过滤（>15%剔除）
DIVERGENCE_MAX = 0.15          # 当前价偏离买点价超 15% → 已涨/跌出一段，追高风险大
# 买点类型 → (类型加分, 新鲜度衰减率)——对齐 chanlun 的 BUY_TYPE_BONUS/RECENCY_DECAY
_SIGNAL_BONUS = {"二买": 30.0, "一买": 10.0, "三买": 14.0}  # 2026-09-25: 二买为王（5日期望全场最高）
_DECAY = {"二买": 3, "一买": 5, "三买": 7}   # 二买衰减慢（30年+700天双口径最优）
# 兜底窗口（远比 chanlun 宽松，仅防远古信号）：day 60 / week 12 / m30 40
_MAX_AGE = {"day": 60, "week": 12, "m30": 40}
_MIN_BARS = {"day": 60, "week": 40, "m30": 120}


def _period_of(strategy: str) -> str:
    return strategy.split("_", 1)[1] if "_" in strategy else "day"


def _fetch_df(fetcher: Any, code: str, period: str):
    # 2026-10-22 宝哥令：移除 baostock fallback（全局锁串行+登录挂起曾致全市场扫描卡 18 分钟），
    # 恢复纯腾讯直拉（十月初速度）；单只失败由上层记 fetch_errors 跳过，不阻塞整轮。
    if period == "day":
        return fetcher.get_daily_data(code, days=426)
    if period == "week":
        return fetcher.get_weekly_data(code, days=426)
    return fetcher.get_minute_data(code, period=period, count=800)


def _eval_stock(code: str, df: Any, period: str, recency_bars: int, buy_kind: str = "二买",
                expired_ok: bool = False) -> Optional[Dict[str, Any]]:
    """单只股票 → 最新买点信号（无则不返回）。

    chanlun 同款打分：类型分档衰减（_DECAY）+ 涨幅偏离过滤（DIVERGENCE_MAX）。
    recency_bars 此处用作兑底硬窗口（_MAX_AGE），真正排序靠 decay 分数。
    buy_kind：day 周期只放行该买点类型（二买策略=二买，三买策略=三买；一买始终不放）。
    """
    if df is None or df.empty or len(df) < _MIN_BARS.get(period, 60):
        return None
    result = analyze(df, period=period)  # 2026-09-10: 传入周期，剔除未收盘K线（对齐 TV confirmedBarsOnly）
    signals = [s for s in result["signals"] if s.kind.endswith("买")]
    if not signals:
        return None
    # 2026-09-18 修复（宝哥怒斥粤电力A一买后出二卖未降级）：
    # 买点之后若出现卖出信号（一卖/二卖/三卖）→ 买点失效，返回 invalidated 降级标记。
    sells = [s for s in result["signals"] if s.kind in ("一卖", "二卖", "三卖")]
    # 兑底窗口过滤（宽），排除远古信号
    n = len(df)
    cur_close = float(df["close"].iloc[-1])
    recent = []
    for s in signals:
        bars_ago = n - 1 - s.x
        if 0 <= bars_ago <= recency_bars:
            recent.append((s, bars_ago))
    if not recent:
        return None
    # 优先选最新信号（一买可能滞后启动，不做类型优先；都在窗口内就取最新）
    recent.sort(key=lambda item: item[1])
    # 2026-09-26 修复（宝哥定：杉杉9-18案例）：同一根K多买点归一按缠论语义词——
    # ① 该K上有底背离/底盘背（新低+背驰）→ 归一为一买（背驰买点一定是一买，铁律）
    # ② 否则三买>二买>一买（结构最强优先，与TV叠标对齐）
    _kind_pri = {"三买": 3, "二买": 2, "一买": 1}
    if len(recent) > 1:
        _min_ago = min(item[1] for item in recent)
        _same_x = [s for s, a in recent if a == _min_ago]
        _sx = _same_x[0].x
        _has_div = any(d.kind in ("底背离", "底盘背") and int(d.x) == _sx for d in result["signals"])
        if _has_div:
            _best_kind = "一买"
        else:
            same_kinds = sorted({s.kind for s in _same_x}, key=lambda k: -_kind_pri.get(k, 0))
            _best_kind = same_kinds[0]
        # 2026-09-26 夜修（207只静默失败案例）：引擎背离标签与买点标签独立生成——
        # 同K有背离但引擎未在谈K标"一买"时，next() 会 StopIteration 且错误消息为空串，
        # 侯选静默消失（抓游20%侯选池）。改代默认值 None + 回退到最高优先级可用 kind。
        best_s = next((s for s in _same_x if s.kind == _best_kind), None)
        if best_s is None:
            best_s = _same_x[0]
        best_ago = _min_ago
        best_s._multi_kind_note = f"同K多种买点({'/'.join(sorted({s.kind for s in _same_x}, key=lambda k: -_kind_pri.get(k,0)))})按语义归一为{_best_kind}"
    else:
        best_s, best_ago = recent[0]
    # ---- 2026-11-04 宝哥令（缠论正名）：二买低点必须不破前一买低点 ----------------
    # 标准定义：二买 = 一买后次级别回调不创新低。破前低 = 原一买作废、下跌延续，
    # 该低点即便背驰也只是新的一买候选，绝非二买（chan.py treat_bsp2 只查回撤幅度比，
    # 不校验前低，会把下跌中继的背驰低点误标成二买）→ 选股直接剔除假二买。
    if best_s.kind == "二买":
        _pre1s = [s for s in result["signals"] if s.kind == "一买" and s.x < best_s.x]
        if _pre1s:
            _s1 = max(_pre1s, key=lambda s: s.x)
            _low1 = float(df["low"].iloc[_s1.x])
            _low2 = float(df["low"].iloc[best_s.x])
            if _low2 < _low1:
                if expired_ok:
                    return {
                        "code": code, "signal": "二买", "bars_ago": int(best_ago),
                        "expired": True,
                        "expired_reason": f"假二买剔除：二买低{_low2:.2f}破一买低{_low1:.2f}@{str(df['date'].iloc[_s1.x])[:10]}",
                        "date": str(df["date"].iloc[best_s.x]),
                        "last_date": str(df["date"].iloc[-1]),
                        "price": _low2,
                        "deviation": round((cur_close - _low2) / _low2, 4) if _low2 > 0 else 0.0,
                        "score": 0.0,
                        "multi_kind_note": getattr(best_s, "_multi_kind_note", ""),
                    }
                return None
    # ---- 2026-09-26 宝哥怒斥（第二十轮）：确认新鲜度硬闸（day 周期）----
    # 回测口径 = 确认点收盘买入（买点出现后 1~3 根K内建仓，lags 0/3/6 逐级早确认）。
    # 买点 K 距今 >3 根 = 信号已过期（拉升一波后的旧结构），回测期望完全不适用 → 直接不进池。
    # 宁可空池，不端旧饭（2026-09-26 美湖股份 9/16 二买 9/26 还被捞出案例）。
    if period == "day":
        # 2026-09-27 全面审计（退市股幽灵信号 sh600472 案例）：bars_ago 是相对数据尾巴算的，
        # 退市/长期停牌股数据断头十几年，远古信号会被当成新鲜信号放行 → 数据断头防御
        try:
            import datetime as _dt_f
            _last_d = _dt_f.date.fromisoformat(str(df["date"].iloc[-1])[:10])
            if (_dt_f.date.today() - _last_d).days > 15:  # 国庆长假+周末≈10天, 15天安全垫
                return None
        except (ValueError, TypeError, IndexError):
            pass
        if best_ago > 3:
            # 2026-11-13 宝哥令（口径修正，亚盛集团案例）：未跌穿买点K最低价 = 结构未破，不算过期；
            # 只有已跌穿买点K最低价才按过期处理（后续破位硬约束同口径，双保险）
            _sig_low_fresh = float(df.iloc[best_s.x]["low"])
            _post_fresh = df.iloc[best_s.x + 1:]
            _broken_fresh = len(_post_fresh) > 0 and float(_post_fresh["low"].min()) < _sig_low_fresh
            if _broken_fresh:
                if expired_ok:
                    sig_px0 = float(df.iloc[best_s.x]["close"])
                    return {
                        "code": code, "signal": best_s.kind, "bars_ago": int(best_ago),
                        "expired": True,
                        "expired_reason": f"超3根且已跌穿买点K最低价{_sig_low_fresh:.2f}（买点后已走{best_ago}根）",
                        "date": str(df["date"].iloc[best_s.x]),
                        "last_date": str(df["date"].iloc[-1]),
                        "price": sig_px0,
                        "deviation": round((cur_close - sig_px0) / sig_px0, 4) if sig_px0 > 0 else 0.0,
                        "score": 0.0,
                        "multi_kind_note": getattr(best_s, "_multi_kind_note", ""),
                    }
                return None
    _fresh_bonus = 30.0 if (period == "day" and best_ago <= 2) else 0.0
    for sv in sells:
        if sv.x > best_s.x and (n - 1 - sv.x) <= recency_bars:
            sig_bar = df.iloc[best_s.x]
            sig_px = float(sig_bar["close"])
            dev_inv = ((cur_close - sig_px) / sig_px) if sig_px > 0 else 0.0
            return {
                "code": code,
                "signal": best_s.kind,
                "bars_ago": int(best_ago),
                "invalidated": True,
                "invalidated_by": sv.kind,
                "invalidated_date": str(df["date"].iloc[sv.x]),
                "date": str(df["date"].iloc[best_s.x]),
                "last_date": str(df["date"].iloc[-1]),
                "price": sig_px,
                "deviation": round(dev_inv, 4),
                "score": 0.0,
                "low": float(sig_bar["low"]),
                "high": float(sig_bar["high"]),
            }
    rank = BUY_SIGNAL_RANK.get(best_s.kind, 0)
    # 涨幅偏离过滤（chanlun 同款）：当前价偏离信号价 > 15% 剔除
    bar = df.iloc[best_s.x]
    sig_price = float(bar["close"])
    sig_low = float(bar["low"]) if period == "day" else sig_price  # 买点K最低价（破位线）
    # ---- 2026-09-25 定稿（十二轮回测收官）：确认后直接进（等回调/甜蜜区已证伪）----
    # ① 破位硬约束保留（入场时可观测，无前视）：买点后任一低点 < 买点K最低价 → 信号已废，剔除
    # ② 涨一波/回撤仅信息展示，不再加分：端到端配对（同一批有甜区机会样本）
    #    直接进 +2.96%/67% vs 等甜蜜区 -2.30%/32.4% —— 等回调=接飞刀+错过动能（甜区可入场率仅36%）
    made_elastic = ""
    elastic_bonus = 0.0
    rise = None
    dd_now = None
    if period == "day" and cur_close > 0:
        post_after = df.iloc[best_s.x + 1:]
        if len(post_after) > 0 and float(post_after["low"].min()) < sig_low:
            return None  # 破位：买点后已跌穿买点K最低价
        if sig_price > 0:
            H = float(post_after["high"].max()) if len(post_after) else sig_price
            rise = (H - sig_price) / sig_price * 100
            dd_now = (cur_close - H) / H * 100  # 当前相对高点回撤（仅展示）
            if rise >= 3.0:
                made_elastic = f"确认后直接进（涨{rise:+.1f}%/回撤{dd_now:+.1f}%，不等回调）"
            else:
                made_elastic = "买点后未涨3%（直接进口径照常）"
    if sig_price > 0:
        dev = (cur_close - sig_price) / sig_price
        if abs(dev) > DIVERGENCE_MAX:
            if expired_ok:
                return {
                    "code": code, "signal": best_s.kind, "bars_ago": int(best_ago),
                    "expired": True,
                    "expired_reason": f"偏离{dev*100:+.1f}%超{DIVERGENCE_MAX*100:.0f}%上限",
                    "date": str(df["date"].iloc[best_s.x]),
                    "last_date": str(df["date"].iloc[-1]),
                    "price": sig_price,
                    "deviation": round(dev, 4),
                    "score": 0.0,
                    "multi_kind_note": getattr(best_s, "_multi_kind_note", ""),
                }
            return None  # 信号后已大幅涨跌，结构破坏或追高风险大
    # 打分：新鲜度（decay 衰减）+ 类型加分 + 题材热度（2026-09-11 新增 theme_heat 因子）
    decay = _DECAY.get(best_s.kind, 5)
    recency_score = max(0.0, 60.0 - best_ago * decay)
    type_bonus = _SIGNAL_BONUS.get(best_s.kind, 10.0)
    theme = load_hotspot_map().get(code)
    theme_heat = float((theme or {}).get("heat_score") or 0)
    theme_bonus = round(theme_heat * 0.3, 2)  # 题材热度权重 0.3（同高白股策略）
    # 2026-09-30 宝哥令：泛化为 buy_kind——日线二买只留二买，日线三买只留三买（一买两策略都不放）
    if period == "day" and best_s.kind != buy_kind:
        if expired_ok:
            _mkn = getattr(best_s, "_multi_kind_note", "")
            return {
                "code": code, "signal": best_s.kind, "bars_ago": int(best_ago),
                "expired": True,
                "expired_reason": ((_mkn + f"→{buy_kind}策略不放行") if _mkn
                                   else f"归一为{best_s.kind}，{buy_kind}策略不放行"),
                "date": str(df["date"].iloc[best_s.x]),
                "last_date": str(df["date"].iloc[-1]),
                "price": sig_price,
                "deviation": round((cur_close - sig_price) / sig_price, 4) if sig_price > 0 else 0.0,
                "score": 0.0,
                "multi_kind_note": _mkn,
            }
        return None
    # ---- 2026-09-26 宝哥因子（第十八轮回测定案）：量能比 = 信号日成交量 / 前60日均量（不含当日，无前视）----
    # 全市场 35,225 二买样本：缩量(≤2/3)期望+2.05% vs 总体+1.60% vs 放量(≥1.5)+1.14%（单调压制）
    # 关键：缩量本身非 alpha（同股基线缩量桶-0.10%），必须嵌在二买结构里用
    vol_ratio = None
    vol_bonus = 0.0
    vol_tag = ""
    if period == "day" and "volume" in df.columns:
        try:
            _vols = df["volume"].astype(float)
            _xi = int(best_s.x)
            if 60 <= _xi < len(_vols):
                _ma60 = float(_vols.iloc[_xi - 60:_xi].mean())
                if _ma60 > 0:
                    vol_ratio = float(_vols.iloc[_xi]) / _ma60
        except Exception:  # noqa: BLE001
            vol_ratio = None
    if vol_ratio is not None:
        if vol_ratio <= 2 / 3:
            vol_bonus = 15.0
            vol_tag = "量能✓缩量(≤2/3均量)(+15)"
        elif vol_ratio <= 1.0:
            vol_bonus = 8.0
            vol_tag = "量能✓缩量(≤1均量)(+8)"
        elif vol_ratio <= 1.5:
            vol_tag = "量能~常态(1~1.5)(+0)"
        else:
            vol_tag = "放量⚠(>1.5)：低胜率高赔率(达10%率22.9%最高)，保留观察"
    # 2026-09-24 弹性加分已在上面算好（made_elastic / elastic_bonus）
    _elastic_bonus = elastic_bonus
    _elastic_tag = made_elastic
    # ---- 2026-10-09 宝哥令：结构盈亏比标注（结构选股时已固定，比值直接可算）----
    # 止损=买点K最低价（与破位硬约束/出场止损同一条线）
    # 2026-11-19 宝哥令：目标必须用结构位——近60日最高(41.99)不当不正不是顶分型，
    # 中间隔着三卖(33.35)/顶盘背(38.32)等多道结构阻力，画盈亏比完全失真。
    # 改为：目标1=买点前最近的三卖/一卖信号高点（最近上方结构阻力，未突破者），
    #       目标2=再往前一个结构高点；中枢上沿保留为独立目标；无结构阻力时不硬凑
    _txt_target_high = None
    _txt_center_zg = None
    _txt_stop_price = None
    _rr_high = None
    _rr_center = None
    _resists = []  # [(price, date, kind), ...] 由近及远（仅未突破的上方结构阻力）
    if period == "day" and cur_close > 0 and sig_low > 0 and cur_close > sig_low:
        _centers = result.get("centers") or []
        _zg = float(_centers[-1].zg) if _centers else None
        _txt_center_zg = round(_zg, 2) if _zg else None
        _txt_stop_price = round(sig_low, 2)
        # 买点之前的上方结构信号（三卖=回抽高点、一卖=顶分型高点、顶盘背/顶背离=结构高点）
        _sig_his = [s for s in result["signals"]
                    if s.kind in ("三卖", "一卖", "顶盘背", "顶背离") and getattr(s, "price", None)
                    and int(getattr(s, "x", 0)) < int(best_s.x)]
        _sig_his = sorted(_sig_his, key=lambda s: int(s.x))
        for s in reversed(_sig_his):
            _p = float(s.price)
            if _p > cur_close and len(_resists) < 2:
                _sx = int(getattr(s, "x", -1))
                _sdate = str(df["date"].iloc[_sx])[:10] if 0 <= _sx < len(df) else ""
                _resists.append((round(_p, 2), _sdate, s.kind))
        # 兜底：结构信号不足两个时，用买点前最近的顶分型高点补（笔端点=天然结构阻力）
        if len(_resists) < 2:
            _have = {r[0] for r in _resists}
            _tops = []
            for f in result.get("fractals") or []:
                _fd = f if isinstance(f, dict) else getattr(f, "__dict__", {})
                if _fd.get("kind") != 1 or not _fd.get("price"):
                    continue
                _fx = int(_fd.get("x", 0))
                if _fx >= int(best_s.x):
                    continue
                _fp = round(float(_fd["price"]), 2)
                if _fp > cur_close and _fp not in _have:
                    _tops.append((_fx, _fp))
            _tops.sort(key=lambda t: t[0])
            for _fx, _fp in reversed(_tops):
                if len(_resists) >= 2:
                    break
                _fdate = str(df["date"].iloc[_fx])[:10] if 0 <= _fx < len(df) else ""
                _have.add(_fp)
                _resists.append((_fp, _fdate, "顶分型"))
        if _resists:
            _txt_target_high = _resists[0][0]
            _rr_high = round((_txt_target_high - cur_close) / (cur_close - sig_low), 2)
        if _zg and _zg > cur_close:
            _rr_center = round((_zg - cur_close) / (cur_close - sig_low), 2)
    return {
        "code": code,
        "signal": best_s.kind,
        "bars_ago": int(best_ago),
        "price": sig_price,
        "low": float(bar["low"]),
        "high": float(bar["high"]),
        "date": str(bar["date"]),
        "last_date": str(df["date"].iloc[-1]),
        "rank": rank,
        "power": best_s.power,
        "deviation": round(dev if sig_price > 0 else 0.0, 4),
        "score": round(recency_score + type_bonus + theme_bonus + _elastic_bonus + vol_bonus + _fresh_bonus, 2),
        "recency_score": round(recency_score, 2),
        "type_bonus": type_bonus,
        "theme_bonus": theme_bonus,
        "elastic_bonus": round(_elastic_bonus, 2),
        "elastic_tag": _elastic_tag,
        "rise": round(rise, 2) if rise is not None else None,
        "dd_now": round(dd_now, 2) if dd_now is not None else None,
        "vol_ratio": round(vol_ratio, 3) if vol_ratio is not None else None,
        "volRatio": round(vol_ratio, 3) if vol_ratio is not None else None,
        "vol_bonus": vol_bonus,
        "vol_tag": vol_tag,
        "fresh_bonus": _fresh_bonus,
        "bars_ago_gate": int(best_ago),
        "theme": theme,
        "decay": decay,
        # ---- 2026-10-09 盈亏比标注（双键，防中转层剥字段）----
        "target_high": _txt_target_high,
        "targetHigh": _txt_target_high,
        "center_zg": _txt_center_zg,
        "centerZg": _txt_center_zg,
        "stop_price": _txt_stop_price,
        "stopPrice": _txt_stop_price,
        "rr_high": _rr_high,
        "rrHigh": _rr_high,
        "rr_center": _rr_center,
        "rrCenter": _rr_center,
        # 2026-11-19 结构阻力目标（买点前最近的三卖/一卖/顶盘背高点，由近及远）
        "resist1_price": (_resists[0][0] if len(_resists) > 0 else None),
        "resist1_date": (_resists[0][1] if len(_resists) > 0 else None),
        "resist1_kind": (_resists[0][2] if len(_resists) > 0 else None),
        "resist1Price": (_resists[0][0] if len(_resists) > 0 else None),
        "resist2_price": (_resists[1][0] if len(_resists) > 1 else None),
        "resist2_date": (_resists[1][1] if len(_resists) > 1 else None),
        "resist2_kind": (_resists[1][2] if len(_resists) > 1 else None),
        "resist2Price": (_resists[1][0] if len(_resists) > 1 else None),
    }


def _m30_entry_check(code: str, entry_bars: int = 3) -> Optional[Dict[str, Any]]:
    """30分入场确认（2026-09-25 定稿：加分项+止损锚，不阻塞直接进）。

    语义：日线二买成立后等首个30分底分型确认再进（700天回测：等底分型+0.95% vs 直接进+0.55%）；
    背离出现=加分（底背离>底盘背），没出现不等（可入场率89%，等背离会空转一半仓位）；
    止损=该底分型低点×0.99（"未等到组"基线-1.24%≈底分型天然滤烂票）。
    """
    try:
        from data_provider.tencent_fetcher import TencentFetcher
        _f = TencentFetcher()
        df30 = _f.get_minute_data(code, period="m30", count=800)
        if df30 is None or df30.empty or len(df30) < 60:
            return None
        res30 = analyze(df30, period="m30")
        frs = res30.get("fractals", [])
        if not frs:
            return None
        last = frs[-1]
        if last.kind != -1:
            return None
        # 找最近卖点后的底分型（回调段）
        sells30 = [s for s in res30["signals"] if s.kind.endswith("卖")]
        recent_sell_x = sells30[-1].x if sells30 else -1
        if last.x < recent_sell_x:
            return None
        # 背驰/盘背检测：末端底分型附近有背离信号（引擎 signals 里的 背驰类）
        divs = [s for s in res30["signals"] if any(k in s.kind for k in ("背", "盘背", "背离", "盘整背驰"))]
        has_div = any(s.x >= last.x - 4 for s in divs)
        dt = str(df30["date"].iloc[last.x])[:16] if last.x < len(df30) else ""
        # ---- 2026-10-09 宝哥令：30分盈亏比（止损=底分型低点×0.99；目标=近60根30K最高）----
        _cur30 = float(df30["close"].iloc[-1])
        _hi30 = float(df30["high"].tail(60).max())
        _stop30 = round(float(last.price) * 0.99, 3)
        _rr_m30 = None
        _tgt30 = None
        if _cur30 > 0 and _cur30 > _stop30:
            _tgt30 = round(_hi30, 2)
            if _hi30 > _cur30:
                _rr_m30 = round((_hi30 - _cur30) / (_cur30 - _stop30), 2)
        return {
            "m30_ready": True,
            "m30_date": dt,
            "m30_fractal_price": float(last.price),
            "m30_divergence": has_div,
            "m30_stop": round(float(last.price) * 0.99, 3),
            # ---- 2026-10-09 盈亏比标注 ----
            "m30_target": _tgt30,
            "m30Target": _tgt30,
            "rr_m30": _rr_m30,
            "rrM30": _rr_m30,
            "cur30": round(_cur30, 3),
        }
    except Exception:  # noqa: BLE001
        return None


def screen_chanpine(
    *,
    market: str = "cn",
    max_results: int = 20,
    max_universe: Optional[int] = None,
    max_workers: Optional[int] = None,
    period: str = "day",
    buy_kind: str = "二买",
    progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """缠论 Pine 复刻策略主流程（AlphaSift 'chanpine_*' 策略）。"""
    # 2026-11-09 修正：strategy id 需区分二买/三买——此前两策略都返回 chanpine_day，
    # 历史记录把日线三买标成"日线二买"
    _strategy_id = f"chanpine_{period}" + ("3" if buy_kind == "三买" else "")
    from alphasift.config import Config as AConfig
    from alphasift.filter import apply_hard_filters
    from alphasift.normalize import normalize_code
    from alphasift.snapshot import fetch_snapshot_with_fallback
    from alphasift.strategy import load_all_strategies
    from data_provider.tencent_fetcher import TencentFetcher

    if market != "cn":
        raise ValueError("缠论 Pine 策略当前仅支持 A 股（market='cn'）。")

    max_universe = max_universe or _env_int("CHANPINE_MAX_UNIVERSE", 1000)
    max_workers = max_workers or _env_int("CHANLUN_MAX_WORKERS", 12)
    recency_bars = _MAX_AGE.get(period, 60)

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
        required_columns=_required_snapshot_columns(filters),
        fallback_snapshot_path=aconfig.fallback_snapshot_path,
        fallback_max_age_hours=aconfig.snapshot_fallback_max_age_hours,
        market=market,
    )
    snapshot_count = int(len(snapshot_df)) if snapshot_df is not None else 0
    if bool(getattr(snapshot_df, "attrs", {}).get("fallback_used")):
        warnings.append("快照使用 last-good 缓存")
    if snapshot_count == 0:
        return _build_result(strategy=_strategy_id, max_results=max_results,
                             snapshot_count=0, after_filter_count=0, processed_count=0,
                             candidates=[], warnings=["快照为空"], source_errors=source_errors)

    df = apply_hard_filters(snapshot_df, filters)
    # 2026-09-10: exclude STAR(688) / NEEQ(920) codes (user cannot buy)
    if "code" in df.columns:
        _c = df["code"].astype(str).str.replace(r"\D", "", regex=True)
        df = df[~_c.str.startswith(("688", "920"))].reset_index(drop=True)
    after_filter_count = int(len(df))
    if df.empty:
        return _build_result(strategy=_strategy_id, max_results=max_results,
                             snapshot_count=snapshot_count, after_filter_count=0, processed_count=0,
                             candidates=[], warnings=["hard_filters 后无候选"], source_errors=source_errors)

    if "turnover_rate" in df.columns:
        # 2026-09-10: 排序改换手率（成交额/流通市值）而非绝对成交额——
        # 避免千亿大盘用绝对额碾压中小盘，让 100-200 亿高换手中盘股进池
        df = df.sort_values("turnover_rate", ascending=False).reset_index(drop=True)
    elif "amount" in df.columns:
        df = df.sort_values("amount", ascending=False).reset_index(drop=True)
    # 2026-11-24 宝哥令：取消换手率/成交额 Top-N 截断——小盘股（成交额过 8000 万底线）
    # 全量进缠论分析（EMA 仅提醒不拦截），不再被排名挡在池外；0/None = 不截断，环境变量可重新收紧
    max_universe = _env_int("CHANPINE_MAX_UNIVERSE", 0) if max_universe is None else max_universe
    universe = df.head(max_universe) if max_universe and max_universe > 0 else df
    if len(universe) < len(df):
        warnings.append(f"候选池 {len(df)} 只，仅处理排名靠前 {len(universe)} 只")
    else:
        warnings.append(f"候选池 {len(df)} 只，硬筛后全量 {len(universe)} 只进入缠论分析（EMA 仅提醒不拦截；Top-N 截断已取消）")

    # ---- 2026-11-10 宝哥令：日线二买/三买候选池纳入 ETF --------------------------------
    # 股票按换手率前 max_universe（原逻辑不动）；ETF 单独按成交额排名前 CHANPINE_ETF_MAX_UNIVERSE，
    # 两池合并互不挤占名额。C 方案：ETF 加成交额下限（默认5000万）滤掉僵尸ETF控时长。
    # ETF 不走股票 hard_filters（市值/价格区间对 ETF 无意义）；快照失败仅提示跳过，不影响股票链路。
    etf_limit = _env_int("CHANPINE_ETF_MAX_UNIVERSE", 1000)
    etf_min_amount = _env_int("CHANPINE_ETF_MIN_AMOUNT", 50_000_000)
    etf_df = None
    etf_skip_reason = ""
    if etf_limit > 0:
        try:
            import pandas as _pd
            import akshare as _ak
            _etf_raw = None
            try:
                _etf_raw = _ak.fund_etf_spot_em()
            except Exception:
                _etf_raw = None
            if _etf_raw is None or len(_etf_raw) == 0:
                try:
                    _etf_raw = _ak.fund_etf_category_sina(symbol="ETF基金")
                except Exception:
                    _etf_raw = None
            if _etf_raw is not None and len(_etf_raw) > 0:
                def _pick_col(*names):
                    for nm in names:
                        for _c in _etf_raw.columns:
                            if str(_c) == nm:
                                return _c
                    return None
                _c_code = _pick_col("代码", "code")
                _c_name = _pick_col("名称", "name")
                _c_px = _pick_col("最新价", "price")
                _c_amt = _pick_col("成交额", "amount", "成交金额")
                if _c_code and _c_amt:
                    _e = _pd.DataFrame({
                        "code": _etf_raw[_c_code].astype(str).str.replace(r"\D", "", regex=True),
                        "name": _etf_raw[_c_name].astype(str) if _c_name else "",
                        "price": _pd.to_numeric(_etf_raw[_c_px], errors="coerce") if _c_px else float("nan"),
                        "amount": _pd.to_numeric(_etf_raw[_c_amt], errors="coerce"),
                        "industry": "ETF",
                    })
                    _e = _e[(_e["code"].str.len() == 6) & (_e["price"].fillna(0) > 0)
                             & (_e["amount"].fillna(0) >= etf_min_amount)]
                    # 2026-11-10 宝哥令：货币/现金/理财类 ETF 不入池（成交额大但K线平坦，纯噪声）
                    _e = _e[~_e["name"].str.contains("货币|现金|理财", na=False)]
                    etf_df = _e.sort_values("amount", ascending=False).head(etf_limit).reset_index(drop=True)
            if etf_df is None or len(etf_df) == 0:
                etf_skip_reason = "ETF快照不可用或无达标标的（东财/新浪源均失败或过滤后为空）"
        except Exception as _etf_exc:
            etf_skip_reason = f"ETF快照失败: {str(_etf_exc)[:80]}"
        if etf_df is not None and len(etf_df) > 0:
            universe = _pd.concat([universe, etf_df], ignore_index=True)
            warnings.append(f"ETF候选 {len(etf_df)} 只（成交额≥{etf_min_amount / 1e8:.1f}亿，单独排名前{etf_limit}）")
        elif etf_skip_reason:
            warnings.append(f"ETF候选跳过：{etf_skip_reason}")

    # L0.5 月线EMA21门（2026-12-15 宝哥令：chanpine 二买/三买管线与 screening 链同门）
    # 价格>月线EMA21 才进缠论逐票扫描；插在拉K线之前，省全池K线请求；ETF 同受门控。
    try:
        from src.services.screening.monthly_gate import apply_monthly_ema_gate as _mg
        universe, _gate_note = _mg(universe, price_col="price", code_col="code")
        if _gate_note:
            warnings.append(f"🎯 {_gate_note}")
    except Exception as _gate_exc:  # 门故障 fail-open，不阻塞选股
        warnings.append(f"🎯 月线EMA21门跳过: {_gate_exc}")

    fetcher = TencentFetcher()
    hits: List[Dict[str, Any]] = []
    processed = 0
    fetch_errors: List[str] = []
    ema_nonbull: List[str] = []  # 2026-11-25 宝哥令：EMA 非多头仅计数提醒（不再拦截，照常进缠论分析）
    expired_hits: List[Dict[str, Any]] = []  # 2026-11-24：被拦强信号（偏离/新鲜度/策略不放行）不再静默消失
    _source_failed_flag = False  # 2026-11-25 宝哥令：数据源健康门控——失败率超阈值自动中止
    _lock = threading.Lock()

    def _process_row(row: Any):
        if _source_failed_flag:  # 数据源故障已中止：剩余票直接跳过，不再拉K线空转
            return None
        code_raw = row.get("code", "")
        code = normalize_code(code_raw, allow_ticker=True)
        if not code or len(code) != 6:
            return None
        try:
            kdf = _fetch_df(fetcher, code, period)
            # 2026-11-25 宝哥令（缠师原文查证）：EMA 多头排列不再拦截——课25原文“均线系统
            # 只是辅助性工具，不要与中枢混用”；70,906 样本回测多头组全表最差。EMA 状态降为
            # 候选提醒标签（ev["ema_state"]），非多头照常进缠论分析
            _ema_ok = None
            if period == "day":
                _cl = kdf["close"].astype(float)
                if len(_cl) >= 50:
                    _e9 = _cl.ewm(span=9, adjust=False).mean().iloc[-1]
                    _e21 = _cl.ewm(span=21, adjust=False).mean().iloc[-1]
                    _e50 = _cl.ewm(span=50, adjust=False).mean().iloc[-1]
                    _ema_ok = bool(_e9 > _e21 > _e50)
                    if not _ema_ok:
                        ema_nonbull.append(code)  # 仅计数提醒
            ev = _eval_stock(code, kdf, period, recency_bars, buy_kind=buy_kind, expired_ok=True)
            if ev and not ev.get("invalidated") and _ema_ok is not None:
                ev["ema_state"] = "EMA多头" if _ema_ok else "EMA非多头（仅提醒）"
            if not ev or ev.get("invalidated"):
                return ev
            # 2026-09-23 宝哥定稿：day 策略必须带 30分入场确认，有信号特殊标记排前
            # 2026-09-29 定稿：30分底分型确认=加分(+12)；板块ETF共振=必需门票(+20)；大盘MA60多头=纯展示不加分（沪深300口径回测终版）
            if period == "day":
                m30 = _m30_entry_check(code)
                if m30:
                    ev["m30_entry"] = m30
                    ev["score"] = round(float(ev.get("score", 0)) + 12.0, 2)  # 30分底分型确认加权
                try:
                    from src.services.sector_chan_service import etf_resonance, market_ma60_state
                    import datetime as _dt_res
                    _today_res = _dt_res.date.today().isoformat()
                    # 2026-09-28 宝哥令：共振保鲜期=3天（衰减回测 0-1天77.9%/2-3天72.1%/
                    # 6-7天63.6%跌破基线）；锚=今天，过期买点自动掉出窗口→res空→前端显示×
                    ev["res"] = ""  # 2026-09-29 宝哥架构定稿：共振搬到候选产出时逐只查（扫描全池不算）
                    _mk = market_ma60_state()
                    ev["mkt_bull"] = bool(_mk.get("bull"))
                    # 2026-11-13 宝哥令：周线状态（Stage 2 背景口径）随候选输出，前端直接可见
                    try:
                        from src.services.user_pool_scan import _weekly_state as _ws_fn  # 函数内懒加载避免循环导入
                        ev["week_state"] = _ws_fn(code, fetcher)
                    except Exception:
                        ev["week_state"] = None
                    if ev["res"]:
                        ev["score"] = round(float(ev.get("score", 0)) + 20.0, 2)  # 共振加权（3日胜率65%的门票）
                    # 2026-09-29 宝哥令（沪深300口径回测终版）：大盘共振不加分，只保留展示字段
                except Exception:  # noqa: BLE001
                    pass
            return ev
        except Exception as exc:  # noqa: BLE001
            return {"__error__": f"{code}: {exc}"}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_process_row, row): i for i, (_, row) in enumerate(universe.iterrows())}
        for future in as_completed(futures):
            try:
                result = future.result(timeout=30)  # 2026-10-22: 单只卡死 30s 即跳过，防拖垮整轮
            except Exception as exc:  # noqa: BLE001
                with _lock:
                    fetch_errors.append(str(exc))
                continue
            with _lock:
                processed += 1
                if isinstance(result, dict) and result.get("__error__"):
                    fetch_errors.append(result["__error__"])
                    # 2026-11-25 宝哥令：数据源健康门控——失败率超 30%（样本≥50）自动中止；
                    # 风暴期每票 25s 失败重试空转一小时且产物不可信（九阳/赛福天幻影信号教训）
                    if (not _source_failed_flag and processed >= 50
                            and len(fetch_errors) / processed > 0.3):
                        _source_failed_flag = True
                elif isinstance(result, dict) and result.get("expired"):
                    expired_hits.append(result)
                elif isinstance(result, dict):
                    hits.append(result)
                if progress is not None and processed % 50 == 0:
                    try:
                        progress(processed, len(universe), len(hits))
                    except Exception:  # noqa: BLE001
                        pass

    if fetch_errors:
        sample = " | ".join(fetch_errors[:5])
        suffix = f" | +{len(fetch_errors) - 5} more" if len(fetch_errors) > 5 else ""
        warnings.append(f"K线获取/计算失败 {len(fetch_errors)} 只：{sample}{suffix}")

    # 2026-11-25 宝哥令：数据源健康门控——中止后候选清空（风暴期杂源数据不可信，幻影信号教训）
    if _source_failed_flag:
        _fail_rate = round(len(fetch_errors) / max(processed, 1) * 100, 1)
        warnings.append(
            "⛔ 数据源故障自动中止：失败率 %s%%（%d/%d 失败），剩余票已跳过且候选清空——"
            "风暴期产物不可信（幻影信号教训），等数据源恢复再跑（域名轮换通常数小时自愈）"
            % (_fail_rate, len(fetch_errors), processed))
        hits.clear()

    # 2026-11-25 宝哥令：EMA 非多头不再拦截——计数与样例进选股提示（纯提醒，候选带 ema_state 标签）
    if ema_nonbull:
        _ema_sample = " | ".join(ema_nonbull[:5])
        _ema_suffix = f" | +{len(ema_nonbull) - 5} more" if len(ema_nonbull) > 5 else ""
        warnings.append(
            f"💡 EMA非多头提醒：{len(ema_nonbull)} 只非多头排列照常入池分析（不拦截；{_ema_sample}{_ema_suffix}）")

    # 2026-11-24 宝哥令：被拦强信号不再静默消失——偏离超限/新鲜度超限的三买/二买在选股提示里露脸，
    # 标注已走远仅供观察（九阳股份案例：三买@9-22 后翻三倍，策略 9-30 上线时已偏离+31% 被静默丢弃）
    if expired_hits:
        expired_hits.sort(key=lambda h: -(h.get("deviation") or 0))
        _enames = "、".join(f"{h.get('name')}({h.get('code')})" for h in expired_hits[:5])
        _esuffix = f" …+{len(expired_hits) - 5} more" if len(expired_hits) > 5 else ""
        warnings.append(
            "⏳ 被拦强信号 %d 只（偏离超限/新鲜度超限，已走远仅供观察）：%s%s"
            % (len(expired_hits), _enames, _esuffix))

    # 2026-11-13 宝哥令：腾讯挂→东财兑底时，前端选股提示里必须写明（方便 debug）
    if getattr(fetcher, "em_fallback_count", 0) > 0:
        warnings.append(
            "⚠️ 数据源：腾讯K线故障，本轮 %d 次改用东财兑底（%s）"
            % (fetcher.em_fallback_count,
               (getattr(fetcher, "last_fallback_reason", "") or "原因未知")[:140]))

    # 2026-09-09 20:48 宝哥指正：排序不用 hard max_age（信号可能隔几天才启动），
    # 按 chanlun 逻辑用打分：decay 新鲜度分数（_eval_stock 已算好 score）+ 类型配额
    name_map = {str(row.get("code", "")): row for _, row in universe.iterrows()}
    # 2026-09-25 宝哥定稿（十二轮回测收官）：day 只做二买（一买双口径垫底已在 _eval_stock 剔除）
    # 排序：共振+20 / 30分底分型+12 / 大盘MA60纯展示 加权后按分数
    # 2026-09-27 全面审计（宝哥令：别等买入才发现）：invalidated（买点后出卖点降级）
    # 信号会从 _process_row 的 return ev 漏进 hits——此处必须排除，否则失效信号混入候选（score=0 垫底）
    # 2026-11-13 宝哥令：周线资格赛（与 day 池同口径）——周线下行禁入，剔除并写明
    # 2026-11-24：expired（被拦强信号）已单独入 expired_hits，不进 hits/主列表，健康度与周线统计同步排除
    _wdown = [h for h in hits if h.get("signal") == buy_kind and not h.get("invalidated")
              and (h.get("week_state") or {}).get("state") == "下行"]
    if _wdown:
        _wnames = "、".join(str(h.get("code")) for h in _wdown[:6])
        warnings.append("周线下行剔除 %d 只（%s%s）——周线中枢下方/近期三卖，Stage 2 背景不成立"
                        % (len(_wdown), _wnames, "…" if len(_wdown) > 6 else ""))
    picked: List[Dict[str, Any]] = sorted(
        (h for h in hits if h.get("signal") == buy_kind and not h.get("invalidated")
         and (h.get("week_state") or {}).get("state") != "下行"),
        key=lambda h: h.get("score", 0), reverse=True,
    )[:max_results]
    if len(picked) < max_results:  # 某种信号不够时补位（按分数）
        # 2026-11-13 修复：补位也必须排除周线下行——否则剔除的票从后门回候选（600313 案例）
        rest = sorted((h for h in hits if h not in picked and not h.get("invalidated")
                       and (h.get("week_state") or {}).get("state") != "下行"),
                      key=lambda h: h.get("score", 0), reverse=True)
        for h in rest:
            if len(picked) >= max_results:
                break
            picked.append(h)
    picked = picked[:max_results]

    # 2026-11-24 宝哥令：过滤漏斗一图流——每层剔除多少只直接进选股提示，
    # 策略强度变化一眼定位在哪一层（周线/新鲜度闸等；EMA 已降为提醒，不进漏斗）
    _sig_pass = sum(1 for h in hits if h.get("signal") == buy_kind and not h.get("invalidated"))
    warnings.append(
        "🎯 过滤漏斗：候选池 %d → 硬筛 %d → K线失败 %d → 缠论信号命中 %d（周线下行剔 %d、被拦强信号 %d 走 expired 档）→ 输出 %d"
        % (snapshot_count, after_filter_count, len(fetch_errors),
           _sig_pass, len(_wdown), len(expired_hits), len(picked)))

    # 2026-11-24 宝哥令：市场情绪仪表盘 L1（涨停池温度计，Martin Luk 方法论）挂进选股提示——
    # 服务失败不影响选股主链；阈值 v0 为定性基线未回测，后续校准
    try:
        from src.services.market_sentiment_service import market_sentiment_state
        _sent = market_sentiment_state()
        if _sent and _sent.get("quote"):
            warnings.append(_sent["quote"])
    except Exception as _sent_exc:  # noqa: BLE001 - 情绪维度不阻塞选股主链
        logger.debug("sentiment attach failed: %s", _sent_exc)

    # 2026-11-13 宝哥令：市场健康度（清单扩张/收缩，Martin Luk 同款）——
    # 有效日线二买候选数记入 strategy_health_history.jsonl（独立于 day池口径），20轮分位播报
    try:
        _cand_n = sum(1 for h in hits if h.get("signal") == buy_kind and not h.get("invalidated")
                      and (h.get("week_state") or {}).get("state") != "下行")
        _hist_path = os.path.join(_PROJECT_ROOT, "chan_backtest", "strategy_health_history.jsonl")
        os.makedirs(os.path.dirname(_hist_path), exist_ok=True)
        _hist = []
        if os.path.exists(_hist_path):
            with open(_hist_path, encoding="utf-8") as _f_h:
                for _ln in _f_h:
                    _ln = _ln.strip()
                    if _ln:
                        try:
                            _hist.append(json.loads(_ln))
                        except Exception:
                            pass
        _by_date = {}
        for _r in _hist:
            # 2026-11-14 修复：按策略+日期去重——二买/三买同天跑不再互相覆盖
            _by_date[(str(_r.get("strategy")), str(_r.get("date")))] = _r
        _today = time.strftime("%Y-%m-%d")
        _past = [_r for (_sk, _d), _r in sorted(_by_date.items())
                 if _d != _today and _sk == _strategy_id][-20:]
        _rec = {"date": _today, "ts": time.strftime("%Y-%m-%d %H:%M"), "strategy": _strategy_id, "cand": _cand_n}
        with open(_hist_path, "a", encoding="utf-8") as _f_h:
            _f_h.write(json.dumps(_rec, ensure_ascii=False) + "\n")
        if len(_past) < 5:
            warnings.append("📊 市场健康度：日线%s候选 %d 只（历史样本不足%d轮，累计≥5轮后出分位）"
                            % (buy_kind, _cand_n, len(_past)))
        else:
            _vals = sorted(int(_r.get("cand", 0)) for _r in _past)
            _below = sum(1 for _v in _vals if _v < _cand_n)
            _ties = sum(1 for _v in _vals if _v == _cand_n)
            _pct = (_below + 0.5 * _ties) / len(_vals) * 100
            _st = ("📈 扩张（可进攻）" if _pct > 75 else ("📉 收缩（降仓防守）" if _pct < 25 else "➡️ 中性"))
            warnings.append("📊 市场健康度：日线%s候选 %d 只｜近20轮中位 %d｜分位 %.0f%% → %s"
                            % (buy_kind, _cand_n, _vals[len(_vals) // 2], _pct, _st))
    except Exception:
        pass
    candidates = []
    for index, h in enumerate(picked):
        code = h["code"]
        row = name_map.get(code, {})
        # 2026-09-26 夜修（宝哥：行业空白）：快照无 industry 列 → 东财行业映射兜底
        # 2026-11-10 修复：ETF 合并后股票行 industry 列为 NaN，str(nan)="nan" 且阻断行业兜底
        _raw_ind = row.get("industry")
        if _raw_ind is None:
            _industry = ""
        else:
            try:
                _industry = "" if _raw_ind != _raw_ind else str(_raw_ind)  # NaN != NaN → 视为空
            except Exception:
                _industry = str(_raw_ind)
        if not _industry:
            try:
                from src.services.sector_chan_service import stock_industry, stock_business_desc
                _industry = stock_industry(code) or stock_business_desc(code) or ""
            except Exception:  # noqa: BLE001
                _industry = ""
        if not _industry and h.get("theme"):
            _industry = str((h.get("theme") or {}).get("topic") or "")
        # ---- 2026-09-26 夜修（宝哥：风险列 unknown）：引擎规则风险标签 ----
        _risk_flags: List[str] = []
        _vt = h.get("vol_tag") or ""
        if "放量" in _vt:
            _risk_flags.append("量能放量(>1.5均量)")
        _dv = float(h.get("deviation") or 0)
        if abs(_dv) > 0.10:
            _risk_flags.append(f"距买点{_dv * 100:+.0f}%（仓位轻量化）")
        _ddn = h.get("dd_now")
        if _ddn is not None and float(_ddn) <= -8:
            _risk_flags.append(f"高位回撤{_ddn:.0f}%（防破位）")
        # 2026-11-13 宝哥令：周线状态必须写在每只票的详情里（风险标签区每卡必渲染），不是只在顶部提示
        _ws = h.get("week_state") or {}
        if _ws.get("state") == "抬升":
            _risk_flags.insert(0, "周线抬升↑（Stage 2 背景成立）")
        elif _ws.get("state") == "震荡":
            _risk_flags.insert(0, "周线震荡→（中枢内·降档）")
        elif _ws.get("state") == "下行":
            _risk_flags.insert(0, "周线下行↓（禁入·漏网）")
        # 2026-11-06 修正：前端 StockScreeningPage 只认英文枚举(high/medium/low)，
        # 中文"高/中/低"会被渲染成"待评估"——改输出英文，展示层由前端映射回中文
        _risk_level_zh = ("高" if (_risk_flags and ("放量" in _risk_flags[0] or abs(_dv) > 0.12))
                          else ("中" if _risk_flags else "低"))
        _risk_level = {"高": "high", "中": "medium", "低": "low"}.get(_risk_level_zh, "low")
        screen_score = float(h.get("score", 0))
        m30 = h.get("m30_entry") or {}
        m30_ready = bool(m30.get("m30_ready"))
        # 2026-09-23 宝哥令：30分入场确认必须醒目（行业不让人看漏）——
        # 单独字段 + reason 前缀警告 + 标记
        _tag = ""
        if m30_ready:
            _tag = "⭐【30分入场确认 ✓】"
        if h.get("fresh_bonus"):
            _tag += "🔥【确认新鲜·买点距今≤2根K】"
        _elastic = h.get("elastic_tag") or ""
        # 2026-09-25 宝哥令：加分明细逐项✓✗写清楚（共振/大盘MA60/30分底分型/背驰/止损），不含混
        _res_txt = (f"共振✓[{h.get('res')}](+20)" if h.get("res")
                    else "共振✗板块未发动(+0)")
        _mkt_txt = ("大盘MA60多头✓(展示·不加分)" if h.get("mkt_bull")
                    else "大盘MA60空头✗(+0)")
        _m30_txt = (f"30分底分型✓[@{(m30.get('m30_date') or '')[:16]} 价{m30.get('m30_fractal_price')}](+12)"
                    f"背驰{'✓' if m30.get('m30_divergence') else '✗'}"
                    if m30_ready else "30分底分型✗(+0)·不阻塞直接进")
        # 2026-09-30 宝哥令：出场改日线离场；止损=日线买点K最低价（回测0930：E2+止损胜率60-61.5%/被打率15-18%）
        _exit_txt = ("出场=日线顶分型确认后次日开盘；止损=日线买点K最低价%.2f（跌穿无条件走）"
                     % float(h.get("low") or 0)) if h.get("low") else ""
        _rec_txt = (f"；题材[{h['theme']['topic']} 热度{h['theme']['heat_score']}]"
                    if h.get("theme") else "")
        # 2026-10-09 宝哥令：盈亏比标注进 reason（结构已定，比值直接算）
        _rr_txt = ""
        if h.get("rr_high") is not None:
            _rr_txt = (f"；【盈亏比】日线 {(h.get('rr_high'))}(目标前高{h.get('target_high')})"
                       + (f"/中枢{h.get('center_zg')}({h.get('rr_center')})" if h.get("rr_center") is not None else "")
                       + f"，止损{h.get('stop_price')}"
                       + (f"；30分 {m30.get('rr_m30')}(目标{m30.get('m30_target')})" if m30_ready and m30.get("rr_m30") is not None else ""))
        _vol_txt = h.get("vol_tag") or "量能比?未知(+0)"
        # 2026-11-13 宝哥令：周线状态进 reason，页面直接可见
        _ws = h.get("week_state") or {}
        _wk_txt = ("；【周线】%s（%s）" % (_ws.get("state"), _ws.get("detail", ""))) if _ws.get("state") else ""
        # 2026-11-10 宝哥令：偏离锚=确认收盘价（回测口径）；另列"距止损"=现价到买点K最低价的真实风险距离
        _stop_px = _safe_float(h.get("stop_price")) or _safe_float(h.get("low"))
        _cur_px = _safe_float(row.get("price"))
        _stop_dist_pct = None
        _stop_dist_txt = ""
        if _stop_px and _cur_px and _cur_px > 0:
            _stop_dist_pct = round((_cur_px - _stop_px) / _cur_px * 100, 1)
            _stop_dist_txt = f"{_stop_dist_pct:.1f}%（止损{_stop_px:.2f}）"
        reason = (
            f"{_tag}缠论Pine {period} {h['signal']}（{h['date']}，距当前{h['bars_ago']}根K线，"
            f"信号价 {h['price']:.2f}，偏离 {h.get('deviation', 0)*100:+.1f}%"
            + (f"，结构[{_elastic}]" if _elastic else "")
            + (f"；当前价 {_cur_px}；距止损 {_stop_dist_txt}" if _stop_dist_txt else f"；当前价 {_cur_px}")
            + f"；背驰力度 {h['power']:.4f}）"
            + _rec_txt
            + _rr_txt
            + f"；【加分明细】{_res_txt} | {_mkt_txt} | {_m30_txt}"
            + (f" | {_vol_txt}" if _vol_txt else "")
            + (f"；【{_exit_txt}】" if _exit_txt else "")
            + _wk_txt
        )
        # 2026-09-28 宝哥令：涨跌停栅门（与高白同口径）——当日跌停锁死不可当买点
        _chg = _safe_float(row.get("change_pct"))
        if _chg is not None and _chg <= -9.8:
            return
        # 2026-09-29 宝哥令：每只候选必须带对应ETF（不管是否共振都显示）
        _ef_l = []
        _ec2 = ""
        _enm2 = ""
        try:
            from src.services.sector_chan_service import _etfs_for_stock as _es2, _ETF_NAME as _en2
            _ef_l = _es2(code) or []
            from src.services.sector_chan_service import etf_display_name as _dn2
            if _ef_l:
                _ec2 = str(_ef_l[0])[-6:]
                _enm2 = _dn2(_ef_l[0])
        except Exception:
            pass
        # 2026-09-29 宝哥架构定稿：共振=候选加分标注项，选出后再逐只查（只查 5~10 只，快）
        # （02:33 修复：此处作用域无 ev，曾写 ev["res"] 直接 NameError → 选股中断）
        _res_here = ""
        try:
            from src.services.sector_chan_service import etf_resonance as _er2
            import datetime as _dt_r2
            _res_here = _er2(code, _dt_r2.date.today().isoformat(), pre_days=3, post_days=2, level="m30") or ""
        except Exception:
            _res_here = ""
        if _res_here:
            screen_score = float(screen_score) + 20.0   # 共振+20（原eval层逻辑搬到候选层）
        candidates.append({
            "rank": index + 1,
            "code": code,
            "name": (lambda _v: "" if _v is None or _v != _v else str(_v))(row.get("name", "")),
            "etf_code": _ec2,
            "etf_name": _enm2,
            "score": round(screen_score, 2),
            "screen_score": round(screen_score, 2),
            # 2026-09-23 宝哥令：30分入场确认 → 醒目独立字段（前端可渲染金色/星标）
            "m30_entry_ready": m30_ready,
            "m30_entry_flag": _tag if m30_ready else "",
            "fresh_bonus": h.get("fresh_bonus", 0.0),
            "fresh_flag": "🔥买点距今≤2K" if h.get("fresh_bonus") else "",
            "m30_entry": ({
                "date": m30.get("m30_date"),
                "fractal_price": m30.get("m30_fractal_price"),
                "divergence": m30.get("m30_divergence"),
                "stop_hint": round(float(m30.get("m30_fractal_price") or 0) * 0.99, 2),
                "target": m30.get("m30_target"),
                "rr": m30.get("rr_m30"),
            } if m30_ready else None),
            # ---- 2026-10-09 盈亏比标注（双键，防中转层剥字段）----
            "rr_high": h.get("rr_high"),
            "rrHigh": h.get("rr_high"),
            "rr_center": h.get("rr_center"),
            "rrCenter": h.get("rr_center"),
            "rr_m30": (m30.get("rr_m30") if m30_ready else None),
            "rrM30": (m30.get("rr_m30") if m30_ready else None),
            "target_high": h.get("target_high"),
            "targetHigh": h.get("target_high"),
            "center_zg": h.get("center_zg"),
            "centerZg": h.get("center_zg"),
            "stop_price": h.get("stop_price"),
            "stopPrice": h.get("stop_price"),
            "elastic_tag": _elastic,
            "elastic_bonus": h.get("elastic_bonus", 0.0),
            "reason": reason,
            "price": _safe_float(row.get("price")),
            "change_pct": _safe_float(row.get("change_pct")),
            "amount": _safe_float(row.get("amount")),
            "industry": _industry,
            "stop_dist_pct": _stop_dist_pct,
            "signal": h["signal"],
            "signal_date": h["date"],
            "signal_price": h["price"],
            "signal_bars_ago": h["bars_ago"],
            # ---- 2026-11-13 周线状态（双键防中转层剥字段）----
            "week_state": (h.get("week_state") or {}).get("state"),
            "weekState": (h.get("week_state") or {}).get("state"),
            "week_detail": (h.get("week_state") or {}).get("detail"),
            "deviation": h.get("deviation"),
            "theme": h.get("theme"),
            "theme_heat": (h.get("theme") or {}).get("heat_score"),
            "res": _res_here,
            "mkt_bull": h.get("mkt_bull"),
            "vol_ratio": h.get("vol_ratio"),
            "volRatio": h.get("vol_ratio"),
            "vol_tag": h.get("vol_tag"),
            "risk_level": _risk_level,
            "riskLevel": _risk_level,
            "risk_flags": _risk_flags,
            "riskFlags": _risk_flags,
            # 2026-11-06 补风险摘要：前端详情页读 r.riskSummary，没值整段不渲染
            "risk_summary": ("；".join(_risk_flags) if _risk_flags
                             else "未见放量/大幅偏离/高位回撤风险标记"),
            "riskSummary": ("；".join(_risk_flags) if _risk_flags
                            else "未见放量/大幅偏离/高位回撤风险标记"),
            "period": period,
            # 2026-09-09: 补齐 factor_scores（与缠论策略对齐，LLM 排序/前端都能用）
            # 2026-09-11: 新增 chanpine_theme（题材热度因子）
            # 2026-09-23: 新增 chanpine_elastic（浅回踩弹性因子）+ chanpine_m30（30分确认）
            "factor_scores": {
                "chanpine_recency": h.get("recency_score", 0.0),
                "chanpine_type": h.get("type_bonus", 0.0),
                "chanpine_theme": h.get("theme_bonus", 0.0),
                "chanpine_elastic": h.get("elastic_bonus", 0.0),
                "chanpine_m30": 12.0 if m30_ready else 0.0,
                "chanpine_vol": h.get("vol_bonus", 0.0),
                "chanpine_fresh": h.get("fresh_bonus", 0.0),
                "chanpine_decay": h.get("decay", 5),
                "signal_bars_ago": h["bars_ago"],
                # ---- 2026-10-09 盈亏比标注芯片 ----
                "rr_high": h.get("rr_high"),
                "rr_center": h.get("rr_center"),
                "rr_m30": (m30.get("rr_m30") if m30_ready else None),
            },
        })

    return _build_result(strategy=_strategy_id, max_results=max_results,
                         snapshot_count=snapshot_count, after_filter_count=after_filter_count,
                         processed_count=processed, candidates=candidates,
                         warnings=warnings, source_errors=source_errors,
                         hit_count=len(hits), period=period)


def _safe_float(v) -> Optional[float]:
    try:
        if v is None or v != v:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _build_result(*, strategy: str, max_results: int, snapshot_count: int,
                  after_filter_count: int, processed_count: int, candidates: List[Dict[str, Any]],
                  warnings: List[str], source_errors: List[str],
                  hit_count: Optional[int] = None, period: str = "day") -> Dict[str, Any]:
    return {
        "source": "dsa_chanpine",
        "contract_version": "1",
        "run_id": uuid.uuid4().hex[:12],
        "strategy": strategy,
        "market": "cn",
        "snapshot_count": snapshot_count,
        "after_filter_count": after_filter_count,
        "processed_count": processed_count,
        "candidate_count": len(candidates),
        "candidates": candidates,
        "warnings": warnings,
        "source_errors": source_errors,
        "chanpine": {
            "period": period,
            "hit_count": hit_count if hit_count is not None else len(candidates),
        },
    }


if __name__ == "__main__":
    _args = sys.argv[1:]
    _period = "day"
    _codes: List[str] = []
    for _a in _args:
        if _a in ("day", "week", "m30"):
            _period = _a
        else:
            _codes.append(_a)
    if _codes:
        # 单票调试：直接输出信号
        from data_provider.tencent_fetcher import TencentFetcher
        _f = TencentFetcher()
        for _c in _codes:
            _c = re.sub(r"\D", "", _c)
            _df = _fetch_df(_f, _c, _period)
            _r = _eval_stock(_c, _df, _period, _MAX_AGE.get(_period, 60))
            if _r:
                print(f"{_c}: {_r['signal']} @ {_r['date']} 价{_r['price']:.2f} 距当前{_r['bars_ago']}根 偏离{_r.get('deviation', 0)*100:+.1f}% [{_r.get('elastic_tag', '')}]")
                if _period == "day":
                    _m30 = _m30_entry_check(_c)
                    if _m30:
                        print(f"    ⭐【30分入场确认✓】底分型@{(_m30.get('m30_date') or '')[:16]} 价{_m30.get('m30_fractal_price')} 背驰{_m30.get('m30_divergence')}")
                    else:
                        print(f"    ⚠️30分无入场信号（等回调成段/背驰）")
            else:
                print(f"{_c}: 无新鲜买点信号")
    else:
        _res = screen_chanpine(period=_period, max_results=20)
        print(f"chanpine_{_period}: 快照{_res['snapshot_count']} 过滤{_res['after_filter_count']} "
              f"命中{_res.get('chanpine', {}).get('hit_count')} 候选{len(_res['candidates'])}")
        for _c in _res["candidates"]:
            # 2026-09-23 宝哥令：30分入场确认醒目标记
            _star = " ⭐【30分入场确认✓】" if _c.get("m30_entry_ready") else ""
            _el = f" [{_c['elastic_tag']}]" if _c.get("elastic_tag") else ""
            print(f"  {_c['rank']}. {_c['name']}({_c['code']}) {_c['signal']}{_el}{_star} {_c['signal_date']} 价{_c['price']}")
            if _c.get("m30_entry_ready"):
                _m = _c.get("m30_entry") or {}
                print(f"      └─ 30分底分型@{(_m.get('date') or '')[:16]} 价{_m.get('fractal_price')} 背驰{'✓' if _m.get('divergence') else '✗'} 止损~{_m.get('stop_hint')}")
        for _w in _res["warnings"]:
            print(f"  [WARN] {_w}")