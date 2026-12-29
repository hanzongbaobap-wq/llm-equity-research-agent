# -*- coding: utf-8 -*-
"""高白股策略引擎 v2（都业华"高帅富/白富美"战法 · 2026-09-11 重构）

宝哥 2026-09-11 22:31 纠正：高白抓的是【5分钟级别的一个调整线段】。

三级别嵌套（核心）：
```
连板/暴涨（连板≥3 或 20日涨幅>60%）
  → 涨到高位，日线出现【顶分型】（调整开始）
  → 日线这段涨幅 ≈ 60分钟一笔 ≈ 5分钟一个"下上下"调整线段
  → 等日线再出【底分型】= 日线三买（未回落进起涨前中枢）
  → 日线三买那根 = 5分钟级别介入机会（回调段完成 + 盘整背驰）
```

硬过滤（宝哥强调）：
  > 5分钟回调必须【成段】（下上下，至少3笔）；若5分钟只走了一笔（未成段），
  > 哪怕日线出底分型也不买。

2026-09-27 重定义定稿（宝哥）：高白 = 连板基因（20日内最长连板≥3 或 断板反包：
第一段连板≥3 → 断板1~3日 → 第二段重新涨停≥1；17:40 纠正：非两段都2板）
+ 30分钟出三买底分型。"20日涨停≥3次"松散条件删除；量能仅展示不打分
（回测：量能对30分三买影响小，放量期望反最高）。

用法：
    python -X utf8 src/services/gaobai_screen.py           # 实时
    python -X utf8 src/services/gaobai_screen.py 20260910  # 指定日期
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.services.chan_pine_engine import analyze  # noqa: E402
from src.services.sector_chan_service import (
    sector_chan_summary, etf_resonance, market_ma60_state,  # 2026-09-25: 高白候选带大盘MA60状态
)  # noqa: E402  2026-09-21 宝哥令：选出的股配对应板块缠论结构

GAOBAI_PARAMS = {
    "min_lianban": 3,
    "min_gain_20d": 0.60,
    "exclude_prefix": ("688", "920"),
    "day_lookback": 30,        # 日线分型查找窗口（根）
    "m5_min_pens": 3,          # 5分钟回调段最少笔数（成段）
    "m5_dev_lookback": 5,      # 5分钟背驰查找窗口（笔）
    "max_candidates": 30,
}

_HOTSPOT_MAP_CACHE: Optional[Dict[str, Any]] = None

# ==================== 累计追踪池（2026-09-13 新增） ====================
TRACK_POOL_PATH = os.path.join(_PROJECT_ROOT, "chan_backtest", "gaobai_track_pool.json")
POOL_MAX_AGE_DAYS = 45   # 入池后最多追踪 45 个自然日


def load_track_pool() -> Dict[str, Any]:
    """读累计池（跨天持久化）。"""
    try:
        with open(TRACK_POOL_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {"updated_at": "", "pool": []}





def narrative_concept_of(etf_code: str) -> str:
    """关联ETF命中"弯道超车叙事候选概念"时返回概念名，否则空串。复用 user_pool_scan 同款逻辑。"""
    global _NARR_CACHE
    if not etf_code:
        return ""
    try:
        mt = os.path.getmtime(os.path.join(_PROJECT_ROOT, "chan_backtest", "concept_etf_monitor_0925.json"))
    except OSError:
        return ""
    if _NARR_CACHE.get("mtime") != mt:
        try:
            doc = json.load(open(os.path.join(_PROJECT_ROOT, "chan_backtest", "concept_etf_monitor_0925.json"), encoding="utf-8"))
            _NARR_CACHE["map"] = doc.get("etf_to_concept") or {}
        except Exception:  # noqa: BLE001
            _NARR_CACHE["map"] = {}
        _NARR_CACHE["mtime"] = mt
    names = _NARR_CACHE.get("map", {}).get(str(etf_code)[-6:]) or []
    return "/".join(names)


_NARR_CACHE = {"mtime": None, "map": {}}

def _trading_day_list() -> List[str]:
    """近90个自然日的交易日列表（含今天，倒序不重要）。2026-09-19 B型出场检查用。"""
    try:
        import akshare as ak
        import datetime as _dt
        _end = _dt.date.today()
        _start = _end - _dt.timedelta(days=120)
        _cal = ak.tool_trade_date_hist_sina()
        _days = [str(x) for x in _cal['trade_date'].astype(str).tolist()]
        return [d for d in _days if _start.strftime('%Y-%m-%d') <= d <= _end.strftime('%Y-%m-%d')]
    except Exception:  # noqa: BLE001
        # 兜底：工作日近似（忽略节假日）
        import datetime as _dt
        _out, _d = [], _dt.date.today()
        while len(_out) < 90:
            if _d.weekday() < 5:
                _out.append(_d.strftime("%Y-%m-%d"))
            _d -= _dt.timedelta(days=1)
        return sorted(_out)


def save_track_pool(doc: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(TRACK_POOL_PATH), exist_ok=True)
    with open(TRACK_POOL_PATH, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)


def merge_into_pool(existing: List[Dict[str, Any]], new_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把近期涨停池并入累计池（2026-09-13：新股需高白资格；已在池的只更新字段）。

    资格（对照复盘盒子）：区间最大连板≥min_lianban 或 涨停≥2次（断板反包/反复涨停）。
    """
    def _qualified(rec: Dict[str, Any]) -> bool:
        """高白资格（2026-09-14 宝哥要求）：三板及以上——
        区间最大连板≥3（连续三板）或 累计涨停≥3次（四天三板/反复涨停）。"""
        return ((rec.get("max_lianban") or rec.get("lianban") or 0) >= 3
                or (rec.get("zt_count") or 0) >= 3)

    by_code = {x["code"]: x for x in existing
               if "ST" not in (x.get("name") or "").upper()}  # 已在池的无条件保留（2026-09-16 修复：资格过滤只用于新股，否则播恩等历史票会被误踢）
    today = time.strftime("%Y-%m-%d")
    for it in new_items:
        code = it["code"]
        # ST 股不入池（2026-09-13 宝哥要求）
        if "ST" in (it.get("name") or "").upper():
            continue
        qualified = _qualified(it)
        if code in by_code:
            cur = by_code[code]
            for k in ("lianban", "max_lianban", "zt_count", "last_zt_date"):
                v = it.get(k)
                if v is not None:
                    cur[k] = v
            cur["last_seen"] = today
            continue
        if not qualified:
            continue
        by_code[code] = {
            "code": code, "name": it.get("name", ""),
            "lianban": it.get("lianban") or it.get("max_lianban") or 0,
            "max_lianban": it.get("max_lianban") or 0,
            "zt_count": it.get("zt_count") or 0,
            "last_zt_date": it.get("last_zt_date") or "",
            "first_seen": today, "last_seen": today,
            "status": "tracking", "note": "新入池(近期涨停)",
        }
    return list(by_code.values())


def _proxy_env() -> None:
    os.environ.setdefault("HTTP_PROXY", "http://127.0.0.1:7897")
    os.environ.setdefault("HTTPS_PROXY", "http://127.0.0.1:7897")


def load_hotspot_map() -> Dict[str, Dict[str, Any]]:
    """读取 DSA hotspot 缓存 → {股票代码: {topic, heat_score, ...}}。"""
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
                        "topic": topic, "heat_score": heat,
                        "state": hs.get("state") or "", "stage": hs.get("stage") or "",
                        "role": st.get("role") or "",
                    }
    except Exception as exc:  # noqa: BLE001
        logger.warning("hotspot 缓存读取失败: %s", exc)
    _HOTSPOT_MAP_CACHE = mapping
    return mapping


def fetch_recent_zt_pool(days: int = 10, date: Optional[str] = None) -> List[Dict[str, Any]]:
    """拉近 N 个交易日全量涨停池并合并（2026-09-13 升级：含断板反包/反复涨停）。

    对照复盘盒子收录口径：三板~最高板 + 断板反包（近期多次涨停）+ 近期涨停过。
    返回合并去重：code/name/lianban(最近一次涨停连板数)/max_lianban(区间最大连板)
                  /zt_count(区间涨停次数)/last_zt_date/limit_up_date
    """
    _proxy_env()
    import akshare as ak
    import datetime as _dt

    if date:
        cand_dates = [date]
    else:
        cand_dates = []
        d = _dt.date.today()
        while len(cand_dates) < days:
            ds = d.strftime("%Y%m%d")
            if d.weekday() < 5 and ds[4:6] not in ("06", "07"):
                cand_dates.append(ds)
            d -= _dt.timedelta(days=1)
        cand_dates.reverse()

    merged: Dict[str, Dict[str, Any]] = {}
    fetched: List[str] = []
    for ds in cand_dates:
        try:
            df = ak.stock_zt_pool_em(date=ds)
            if df is None or df.empty:
                continue
            fetched.append(ds)
            lb_col = "连板数" if "连板数" in df.columns else None
            for _, r in df.iterrows():
                code = str(r["代码"]).zfill(6)
                name = str(r.get("名称", "")).strip()
                if lb_col:
                    try:
                        lb = int(r[lb_col])
                    except Exception:  # noqa: BLE001
                        lb = 1
                else:
                    lb = 1
                cur = merged.get(code)
                if cur is None:
                    merged[code] = {"code": code, "name": name, "lianban": lb, "max_lianban": lb,
                                    "zt_count": 1, "last_zt_date": ds, "limit_up_date": ds}
                else:
                    cur["lianban"] = lb
                    cur["zt_count"] += 1
                    if lb > cur["max_lianban"]:
                        cur["max_lianban"] = lb
                    if ds > cur["last_zt_date"]:
                        cur["last_zt_date"] = ds
                    cur["limit_up_date"] = ds
        except Exception as exc:  # noqa: BLE001
            logger.warning("涨停池 %s 失败: %s", ds, exc)
            continue
    msg = "近期涨停池: 拉取交易日 %s 个, 合并 %d 只" % (len(fetched), len(merged))
    logger.warning(msg)
    print(msg, flush=True)
    return list(merged.values())


# ==================== 核心：三级别嵌套检测 ====================

def _find_first_limit_up_date(df_day: Any) -> str:
    """找最近一次连续涨停的【首板日】（2026-09-11 新增）。

    连板首日 = 从最新一根向前回溯，最近一段连续涨停（日涨幅 ≥ 9.5%）的起点。
    """
    try:
        closes = df_day["close"].astype(float).tolist()
        dates = df_day["date"].astype(str).str[:10].tolist()
        n = len(closes)
        if n < 3:
            return ""
        i = n - 1
        # 向前找最近一个涨停日
        while i > 0 and (closes[i] - closes[i - 1]) / closes[i - 1] < 0.095:
            i -= 1
        if i == 0:
            return ""
        # 继续向前找连续涨停的起点
        j = i
        while j > 0 and (closes[j] - closes[j - 1]) / closes[j - 1] >= 0.095:
            j -= 1
        return dates[j]
    except Exception:  # noqa: BLE001
        return ""


def _qualify_20d(pct20, zt_th):
    """高白资格（2026-09-27 17:40 宝哥纠正定稿，与回测 gaobai_lbfb_0927 同口径）。

    输入：20交易日窗口（含当日）日涨跌幅序列 + 板块涨停阈值（主板9.8/创业19.8）。
    条件（"20日涨停≥3次"松散条件已删，2026-09-27 宝哥令）：
      1) 最长连续涨停 >= 3（连板股）
      2) 断板反包：第一段连板>=3 → 断板1~3个非涨停交易日 → 第二段重新涨停>=1
         （宝哥 17:40 纠正：第一段=正常3板以上股，第二段反包后重新走涨停，非两段都2板）
    注：断板反包第一段已>=3，蕴含最长连板>=3，故它是连板子集（更强，回测+3.92% vs
        全体连板+2.98%）；fb 只作标注/加质子集，不新增资格外样本。
    返回 (最长连板, 是否断板反包, 是否有资格)
    """
    zt = pct20 >= zt_th
    runs, st = [], None
    for k, z in enumerate(zt):
        if z and st is None:
            st = k
        elif not z and st is not None:
            runs.append((st, k - 1)); st = None
    if st is not None:
        runs.append((st, len(zt) - 1))
    ml = max((e - s + 1 for s, e in runs), default=0)
    fb = False
    for k in range(len(runs) - 1):
        s1, e1 = runs[k]
        s2, e2 = runs[k + 1]
        gap = s2 - e1 - 1
        if (e1 - s1 + 1) >= 3 and (e2 - s2 + 1) >= 1 and 1 <= gap <= 3:
            fb = True
            break
    return ml, fb, (ml >= 3 or fb)


def _xyboard(dates_int: List[int], closes: List[float], i_now: int) -> tuple:
    """X天Y板（2026-09-27 逆向工程复盘盒子口径，cal 阈值=3，52只验证 98.1%）。

    连板数=到当日连续涨停数；X天Y板=从今天向前，相邻涨停日非涨停自然日间隔<=3
    并入同轮，从同轮最远涨停日数到今天共 X 个交易日、期间涨停 Y 天。
    涨停阈值由调用方传入 pct 序列（已按板块阈值转 bool）。
    返回 (lb, X, Y)。
    """
    import datetime as _dt
    zt_idx = [k for k in range(max(i_now - 29, 1), i_now + 1)
              if closes[k - 1] > 0 and closes[k] / closes[k - 1] * 100 - 100 >= 9.8]
    if not zt_idx:
        return 0, 0, 0
    last = zt_idx[-1]
    lb = 0
    for k in range(last, -1, -1):
        if closes[k - 1] > 0 and closes[k] / closes[k - 1] * 100 - 100 >= 9.8:
            lb += 1
        else:
            break
    cluster = [last]
    pos = len(zt_idx) - 1
    j = last
    while pos > 0:
        prev = zt_idx[pos - 1]
        try:
            d_cur = _dt.date(dates_int[j] // 10000, dates_int[j] // 100 % 100, dates_int[j] % 100)
            d_prev = _dt.date(dates_int[prev] // 10000, dates_int[prev] // 100 % 100, dates_int[prev] % 100)
        except ValueError:
            break
        if (d_cur - d_prev).days - 1 <= 3:
            cluster.append(prev)
            j = prev
            pos -= 1
        else:
            break
    first = cluster[-1]
    X = i_now - first + 1
    Y = len(cluster)
    return lb, X, Y


def _day_top_bottom(df_day: Any, res_day: Dict[str, Any], start_date: str = ""):
    """日线三买结构检测（2026-09-11 修正：分型必须限定在连板启动之后）。

    都业华逻辑：连板/暴涨 → 高位【顶分型】（调整开始）→ 调整 → 【底分型】= 三买。
    修正点（原实现匹配了连板前的旧分型 → 假信号）：
      - 只考虑 start_date（首板日）之后的日线分型
      - 若连板后只有顶分型（调整中）→ 状态 "等底分型"，不是可介入

    返回 (三买是否成立, 顶分型, 底分型, 说明)
    """
    fractals = res_day.get("fractals", [])
    if not fractals:
        return False, None, None, "日线无分型"
    dates = df_day["date"].astype(str).str[:10].tolist()
    # 只取连板首板日之后的分型
    if start_date:
        fr = [f for f in fractals if f.x < len(dates) and dates[f.x] >= start_date]
    else:
        fr = fractals[-5:]
    if not fr:
        return False, None, None, f"连板后（{start_date}起）日线无分型→仍在连板上涨/未成结构"
    def _zg_ref(top_fx: Any):
        """起涨前中枢上沿参考位（ZG）；无中枢时用近60日最低收盘兜底。

        2026-09-14 修正：不再限定近30根，取顶分型之前最近的一个中枢（真正“起涨前中枢”），
        避免因窗口过窄取不到 ZG、反而用极低兑底值而漏判回踩过深（大晟文化案例）。
        2026-09-21 修正（宝哥：海欣食品/海通发展误判三买案例）：
        中枢延伸常跨越连板起涨点（rightX 在顶分型之后），若要求中枢完全结束于
        顶分型之前（rightX <= top.x），真正的起涨前中枢反被跳过、错用更早的低位
        中枢 → ZG 偏低 → 回调已进中枢却被判三买。
        改为：leftX 在顶分型之前的中枢中，取 rightX 最大（最近延伸）的那个。
        缠论口径：三买 = 离开中枢后首次回调不回中枢内部（底分型低点 > ZG）。
        2026-09-23 修正（宝哥：捷荣技术 002855 案例，TV 对表）：
        仅 leftX<top.x 不够——连板/暴涨后的新中枢（如捷荣 8-20~9-22、ZG13.62/ZD12.02）
        由回踩笔+反弹笔构成，成型时点在顶分型【之后】，用它的 ZG 判三买 = 拿未来数据
        否定已成立买点（未来函数）。
        改为：中枢必须【成型于顶分型之前】（第三笔终点 <= top.x）才可作为起涨前中枢；
        成型时点 = 构成中枢的第三笔 pens[i+2].x2。成型于顶分型之后的不算“起涨前中枢”。
        2026-09-23 二次修正（宝哥最终定稿）：成型时点过滤会把海欣这种“中枢成型于
        顶分型后但 ZG 是起涨前价位”的真中枢也误伤——正确规则是看【提供 ZG 的笔】：
        ZG 必须由顶分型之前结束的笔提供（ZG 价位当时已确立，非未来数据）。见 _zg_before_top。
        """
        centers_ = res_day.get("centers", [])
        pens_ = res_day.get("pens", [])

        def _zg_before_top(c: Any) -> bool:
            """ZG 是否由顶分型之前结束的笔提供（ZG 价位当时已确立，非未来数据）。

            2026-09-23 捷荣案例定稿：ZG = min(前三笔高点)，由高点最小的笔提供；
            若该笔终点在顶分型【之后】，ZG 是顶分型后才出现的价位（如捷荣反弹笔
            9-16~9-22 hi=13.62），不能当起涨前中枢上沿判三买 = 马后炮。
            海欣自检：ZG=5.32 由 8-13~8-24 笔提供（顶分型前结束）→ 保留。
            """
            for i, p in enumerate(pens_):
                if p.x1 == c.leftX:
                    trio = pens_[i:i + 3]
                    if len(trio) < 3:
                        return False
                    his = [max(q.y1, q.y2) for q in trio]
                    zg_pen = trio[his.index(min(his))]
                    return zg_pen.x2 <= top_fx.x
            return False

        rc = [c for c in centers_ if c.leftX < top_fx.x and _zg_before_top(c)]
        if rc:
            best = max(rc, key=lambda c: c.rightX)
            return best.zg, "起涨前中枢"
        closes_ = df_day["close"].astype(float)
        return float(closes_.iloc[-60:].min()), "近60日最低点(无起涨中枢兜底)"

    def _overdeep(top_fx: Any, tag: str):
        """顶分型后最低价已跌破 ZG → 回踩过深，非三买（2026-09-13 修复）。"""
        zg_ref, zg_src_ = _zg_ref(top_fx)
        lows_after = df_day["low"].astype(float).iloc[top_fx.x:].min()
        if lows_after < zg_ref:
            return True, f"{tag}且回调已跌破{zg_src_}上沿{zg_ref:.2f}→回踩过深·非三买（淘汰）"
        return False, None

    # 找最近的 顶→底 分型对
    top = bottom = None
    for i in range(len(fr) - 1, 0, -1):
        a, b = fr[i - 1], fr[i]
        if a.kind == 1 and b.kind == -1:
            top, bottom = a, b
            break
    if top is None:
        if fr[-1].kind == 1:  # 已出顶分型，回踩过深也要淘汰（大晟文化案例）
            _od, _msg = _overdeep(fr[-1], f"连板后已出顶分型({dates[fr[-1].x]})")
            if _od:
                return False, fr[-1], None, _msg
            return False, fr[-1], None, f"连板后已出顶分型({dates[fr[-1].x]})→调整中·等底分型"
        return False, None, None, "连板后无 顶→底 分型对"
    if bottom is None:
        _od, _msg = _overdeep(top, "连板后顶分型后尚无底分型")
        if _od:
            return False, top, None, _msg
        return False, top, None, "连板后顶分型后尚无底分型→调整中"
    # 三买确认：底分型低点 > 起涨前中枢上沿
    zg_before, zg_src = _zg_ref(top)
    if bottom.price <= zg_before:
        return False, top, bottom, f"底分型{float(bottom.price):.2f} 跌破{zg_src}上沿{zg_before:.2f}→非三买"
    return True, top, bottom, f"日线三买：顶{dates[top.x]}→底{dates[bottom.x]} 底分型{float(bottom.price):.2f} > {zg_src}上沿{zg_before:.2f}"


def _m30_has_divergence(res_m30: Dict[str, Any], top_date: str, min_x: Optional[int] = None):
    """30分回调段底背离/底盘背检查（2026-09-18 双轨制扩展）。

    回测逻辑：顶分型之后 30 分回调段末端出现背离/盘背才成立。
    A型（成段≥3笔）专用：min_x 传入末端最后一笔下跌的起点，
    只认可落在【最后一笔下跌内】的信号（末端背驰），拒绝成段早期的旧信号。
    B型（≤2笔）：min_x=None 保持原逻辑（顶分型日后任一信号）。
    返回 (ok, 说明)
    """
    dates30 = res_m30.get("_dates", [])
    if not dates30:
        return False, "30分无日期序列，无法定位顶分型后背离"
    divs = [s for s in res_m30.get("signals", []) if s.kind in ("底背离", "底盘背")]
    if not divs:
        return False, "30分无底背离/底盘背信号"
    recent = [s for s in divs if int(s.x) < len(dates30) and str(dates30[int(s.x)])[:10] > top_date]
    if not recent:
        return False, "30分顶分型后无底背离/底盘背（仅有较早历史信号）"
    if min_x is not None:
        recent = [s for s in recent if int(s.x) >= min_x]
        if not recent:
            return False, "30分成段但末端无底背离/底盘背"
    latest = recent[-1]
    return True, "30分%s@%s" % (latest.kind, str(dates30[int(latest.x)])[:16])



def _m30_single_pen(df_m30: Any, res_m30: Dict[str, Any], top_date: str):
    """30分钟笔数分级（2026-09-18 双轨制，宝哥拍板）。

    高白双轨：
      A型：30分成段≥3笔（首笔向下）→ 不再淘汰，配合末端底背离/底盘背出【一买】信号
           （回测 event_backtest 口径：len(pens)<3 跳过 = 只有成段+背驰才有正期望）
      B型：30分≤2笔 → 原高白路线，背驰检查下沉到 5 分
    返回 (ok, 笔数, 说明)
    """
    d30 = df_m30["date"].astype(str).str[:10].tolist()
    idx30 = next((k for k, dd in enumerate(d30) if dd >= top_date), None)
    if idx30 is None:
        return False, 0, "30分无顶分型后数据"
    pens_after = [p for p in res_m30.get("pens", []) if p.x2 > idx30]
    n = len(pens_after)
    if n == 0:
        return False, 0, "30分顶后未成笔（调整未开始）"
    # 2026-09-18 双轨制（宝哥拍板）：成段不再直接淘汰，交给 A型（成段+末端背驰一买）判定
    if n >= 3:
        if pens_after[0].dir != -1:
            return False, n, f"30分已跌{n}笔但首笔非下行"
        return True, n, f"30分成段{n}笔（下上下）"
    if n == 1:
        if pens_after[0].dir == -1:
            return True, 1, "30分跌一笔完成"
        return False, 1, "30分首笔非下行"
    return True, 2, "30分跌一笔+回抽中"


def _m30_third_buy(df_m30: Any, res_m30: Dict[str, Any], current_price: Optional[float] = None):
    """30分三买底分型：最新分型为底 且 底分型低点 > 最近中枢上沿 ZG。

    都业华："30分钟如果出了三买的底分型" → 此时才找 5 分介入。
    2026-09-28 失效校验（宝哥令，超声电子 000823 案例：三买后跌破ZD仍报可介入）：
      现价 < ZD（跌回中枢内）或 现价 < 底分型低点×0.99（止损位被破）→ 三买失效
    返回 (ok, 说明)
    """
    fr = res_m30.get("fractals", [])
    if not fr:
        return False, "30分无分型"
    if fr[-1].kind != -1:
        return False, "30分最新分型非底（仍在下跌中）"
    bottom = fr[-1]
    centers = res_m30.get("centers", [])
    if not centers:
        return False, "30分无中枢，三买无法确认"
    zg = float(centers[-1].zg)
    zd = float(centers[-1].zd)
    if float(bottom.price) > zg:
        # 2026-09-28 失效校验：三买成立后现价跌破ZD/止损位 = 结构失效（不再可介入）
        if current_price is not None:
            _stop = round(float(bottom.price) * 0.99, 2)
            if current_price < zd:
                return False, (f"30分三买失效：底分型{float(bottom.price):.2f}>ZG{zg:.2f}成立后，"
                               f"现价{current_price:.2f}已跌穿ZD{zd:.2f}（回中枢）→ 非三买，等新结构")
            if current_price < _stop:
                return False, (f"30分三买失效：底分型{float(bottom.price):.2f}>ZG{zg:.2f}成立后，"
                               f"现价{current_price:.2f}已跌破止损位{_stop}（底分型低点×0.99）→ 结构失效")
        return True, f"30分三买底分型（底{float(bottom.price):.2f} > ZG{zg:.2f}）"
    return False, f"30分底分型{float(bottom.price):.2f} 未站上ZG{zg:.2f}"


def _m5_segment_divergence(df_m5: Any, res_m5: Dict[str, Any], top_date: str = ""):
    """5分钟介入点：从【日线顶分型之后】起算，回调段是否成段（≥3笔）+ 背驰。

    2026-09-11 修正（原实现用"最后3笔方向交替"判定——但笔的方向天然交替，等于没过滤）：
    正确做法 = 定位日线顶分型时间，统计该时点之后 5 分钟走了几笔：
      - 仅 1 笔 → 未成段，不介入（宝哥强调的硬过滤）
      - ≥ 3 笔且首笔向下 → 回调成段（下上下）
      - 成段后再看末端背驰 → 可介入

    返回 (是否可介入, 顶分型后笔数, 背驰类型, 说明)
    """
    pens = res_m5.get("pens", [])
    if not pens:
        return False, 0, None, "5分无笔"
    if top_date:
        dates5 = df_m5["date"].astype(str).str[:10].tolist()
        idx0 = next((i for i, d in enumerate(dates5) if d >= top_date), None)
        if idx0 is None:
            return False, 0, None, "5分无顶分型后数据"
        pens_after = [p for p in pens if p.x2 > idx0]
    else:
        pens_after = pens
    n_after = len(pens_after)
    if n_after < GAOBAI_PARAMS["m5_min_pens"]:
        return False, n_after, None, f"5分回调仅{n_after}笔（未成段）"
    if pens_after[0].dir != -1:
        return False, n_after, None, f"5分顶后首笔非下行（{n_after}笔）"
    divs = [s for s in res_m5.get("signals", []) if ("背离" in s.kind or "盘背" in s.kind)]
    if not divs:
        return False, n_after, None, f"5分成段({n_after}笔)但无背驰"
    latest_div = divs[-1]
    if latest_div.x >= (pens_after[0].x1 if pens_after else 0):
        return True, n_after, latest_div.kind, f"5分成段({n_after}笔)+{latest_div.kind}背驰"
    return False, n_after, latest_div.kind, f"5分背驰不在回调段内({latest_div.kind})"


def check_gaobai(code: str, name: str, lianban: int, in_pool: bool = False) -> Optional[Dict[str, Any]]:
    """单只高白股：池条件 → 日线三买 → 60分一笔 → 5分成段背驰。

    in_pool=True：该股已在累计池中（2026-09-13）——跳过池条件断言
    （历史连板股当前 20日涨幅可能已回落，但仍需持续追踪其结构状态）。
    """
    _proxy_env()
    from data_provider.tencent_fetcher import TencentFetcher

    if code.startswith(GAOBAI_PARAMS["exclude_prefix"]):
        return None
    # 2026-09-13 宝哥要求：ST 股全部剔除（名称含 ST/*ST）
    if "ST" in (name or "").upper():
        return None

    fetcher = TencentFetcher()
    # 2026-09-14 修复：120根窗口太短算不出起涨前中枢（大晟文化漏判回踩过深案例）→ 300根
    df_day = fetcher.get_daily_data(code, days=300)
    if df_day is None or df_day.empty or len(df_day) < 25:
        return None

    # 行情字段（提前计算，所有 return 分支都带上，2026-09-13）
    price_v = change_v = None
    try:
        if len(df_day) >= 2:
            price_v = round(float(df_day["close"].iloc[-1]), 2)
            pv = float(df_day["close"].iloc[-2])
            if pv > 0:
                change_v = round((price_v - pv) / pv * 100, 2)
    except Exception:
        pass
    _hs = load_hotspot_map().get(code)
    _theme = _hs
    _industry = (_hs or {}).get("topic", "") if _hs else ""
    # 2026-09-21 宝哥令：热点题材缺省时用东财行业兑底（板块缠论需要行业名匹配ETF）
    if not _industry:
        from src.services.sector_chan_service import stock_industry, stock_business_desc
        _industry = stock_industry(code) or stock_business_desc(code) or ""

    # ==================== 2026-09-27 新口径（宝哥定稿）：高白 = 30分钟出三买 ====================
    # 资格（时间密度）：20个交易日内涨停>=3次 或 20日内最长连板>=3（与回测 ml20>=3 一致；宝哥 15:21 纠偏）
    # 核心信号：30分三买底分型（_m30_third_buy，都业华口径）；日线三买降为加分项(+15)
    # 入场：确认后下一根30K开盘；出场：第一次30分顶分型确认后下一根开盘（无时限）
    # 回测（gaobai_nolookahead_0927，无前视切片）：密集组 +3.06%/62.9%，全体 +1.76%/64.4%
    closes = df_day["close"].astype(float)
    g20 = (float(closes.iloc[-1]) - float(closes.iloc[-21])) / float(closes.iloc[-21])
    _pct = closes.pct_change() * 100
    # 涨停阈值按板块（与回测 gaobai_lbfb_0927 同口径）：主板≥9.8 / 创业板300/301≥19.8
    _zt_th = 19.8 if code[:3] in ("300", "301") else 9.8
    _win20 = _pct.iloc[-20:]
    zt20 = int((_win20 >= _zt_th).sum())
    # 2026-09-27 15:44 资格收紧（宝哥定稿）：20日最长连板>=3 或 断板反包
    _ml, _fb, _qual = _qualify_20d(_win20, _zt_th)
    if not _qual:
        # 2026-09-27 宝哥令：累计池内同样要过资格——三星电气式分散涨停（隔很久一次）
        # 直接出池，不管 in_pool（历史连板再强，当前密度不够就不是高白）
        return {"code": code, "name": name, "lianban": lianban,
                "price": price_v, "change_pct": change_v, "industry": _industry,
                "theme": _theme, "gain_20d": round(g20 * 100, 2),
                "pass": False, "grade": "excluded", "pseudo": True, "zt20": zt20,
                "ml20": _ml,
                "reason": (f"非高白出池：20日涨停{zt20}次/最长连板{_ml}"
                           f"（须20日内最长连板≥3或断板反包：第一段连板≥3→断板1~3日→第二段重新涨停≥1；分散涨停/弱连板不入池）")}

    # X天Y板（复盘盒子口径，纯展示；③ 2026-09-27 宝哥令）
    try:
        _dates_int = [int(str(_d).replace("-", "")) for _d in df_day["date"].astype(str).str[:10]]
        _xy = _xyboard(_dates_int, closes.tolist(), len(closes) - 1)
        xy_board = "%d天%d板" % (_xy[1], _xy[2]) if _xy[1] else ""
        xy_lb = _xy[0]
    except Exception:
        xy_board, xy_lb = "", 0

    # 数据断头防御（退市/长期停牌股 bars 失真，2026-09-27 审计）
    try:
        import datetime as _dt_g
        _last_d = _dt_g.date.fromisoformat(str(df_day["date"].iloc[-1])[:10])
        if (_dt_g.date.today() - _last_d).days > 15:
            return None
    except (ValueError, TypeError, IndexError):
        pass

    # ---- 核心信号：30分三买底分型 ----
    try:
        df_m30 = fetcher.get_minute_data(code, period="m30", count=800)
        res_m30 = analyze(df_m30, period="m30") if df_m30 is not None and len(df_m30) >= 100 else None
    except Exception:  # noqa: BLE001
        res_m30 = None
    _sec_ch = sector_chan_summary(_industry) if _industry else None
    if res_m30 is None:
        return {"code": code, "name": name, "lianban": lianban,
                "price": price_v, "change_pct": change_v, "industry": _industry,
                "theme": _theme, "gain_20d": round(g20 * 100, 2),
                "pass": False, "grade": "wait",
                "reason": "30分数据不足·等下一轮扫描"}

    # 2026-09-30 宝哥令：核心信号链改为 日线三买→30分K一笔→5分成段背驰，_m30_third_buy 不再使用

    # 2026-09-28 宝哥令：涨跌停栅门（南华生物跌停被选/金辰涨停被追）
    # 当日跌停：价格被锁死，结构真假无法反映（无涨跌停限制早已跌破三买）→ 下跌中，不报买点
    _gate_base = {"code": code, "name": name, "lianban": lianban,
                  "price": price_v, "change_pct": change_v, "industry": _industry,
                  "theme": _theme, "gain_20d": round(g20 * 100, 2),
                  "zt20": zt20, "ml20": _ml}
    if change_v is not None and change_v <= -9.8:
        return {**_gate_base, "pass": False, "grade": "wait",
                "reason": (f"当日跌停{change_v}%（价格被锁死，若无涨跌停限制结构或已破）→ "
                           f"下跌中，等跌停打开企稳、重新确认结构再评")}
    # 当日涨停：封板买不进；9-25 审计回测：确认日涨停次日实买仅+0.02% → 不追
    if change_v is not None and change_v >= 9.8:
        return {**_gate_base, "pass": False, "grade": "wait",
                "reason": (f"当日涨停{change_v}%（封板，回测确认日涨停次日实买仅+0.02%）→ "
                           f"涨停不追，等次日回踩不破三买低点再介入")}

    # 量能比（锚定30分最新底分型那天的日量 / 前60日均量，无前视）
    _vol_ratio = None
    _vol_bonus = 0.0
    _vol_tag = ""
    try:
        frs30 = res_m30.get("fractals", [])
        _anchor_date = str(df_m30["date"].iloc[int(frs30[-1].x)])[:10] if frs30 else ""
        _vmask = df_day["date"].astype(str).str[:10] == _anchor_date
        if _anchor_date and _vmask.any():
            _di = int(df_day.index[_vmask][-1])
            _vols = df_day["volume"].astype(float)
            if 60 <= _di < len(_vols):
                _ma60 = float(_vols.iloc[_di - 60:_di].mean())
                if _ma60 > 0:
                    _vol_ratio = float(_vols.iloc[_di]) / _ma60
    except Exception:  # noqa: BLE001
        _vol_ratio = None
    # 量能打分（2026-09-28 宝哥令恢复：方向随数据——放量+5（断板反包放量+4.42/共振组
    # 放量占优）；缩量不再加分（量能对30分三买影响小，2026-09-27 回测）
    _vol_bonus = 0.0
    if _vol_ratio is not None:
        if _vol_ratio <= 2 / 3:
            _vol_tag = "量能·缩量(≤2/3均量)(+0)"
        elif _vol_ratio <= 1.0:
            _vol_tag = "量能·缩量(≤1均量)(+0)"
        elif _vol_ratio <= 1.5:
            _vol_tag = "量能·常态(1~1.5)(+0)"
        else:
            _vol_bonus = 5.0
            _vol_tag = "量能·放量(>1.5)(+5)"

    # 日线三买 → 加分项（不再必要）
    day3_ok = False
    day_buy = None
    day_msg = ""
    try:
        res_day = analyze(df_day, period="day")
        first_lu = _find_first_limit_up_date(df_day)
        day_ok, top, bottom, day_msg = _day_top_bottom(df_day, res_day, first_lu)
        day3_ok = bool(day_ok)
        if day_ok and bottom is not None:
            _day_buy = {"date": str(df_day["date"].iloc[int(bottom.x)])[:10],
                        "low": round(float(df_day["low"].iloc[int(bottom.x)]), 2)}
            day_buy = _day_buy
    except Exception:  # noqa: BLE001
        day3_ok = False
    day3_bonus = 15.0 if day3_ok else 0.0

    _base = {"code": code, "name": name, "lianban": lianban,
             "price": price_v, "change_pct": change_v, "industry": _industry,
             "theme": _theme, "gain_20d": round(g20 * 100, 2),
             "zt20": zt20, "ml20": _ml,
             "day_ok": day3_ok, "day_buy": day_buy, "day_msg": day_msg,
             "xy_board": xy_board, "xy_lb": xy_lb, "fanbao": _fb,
             "day3_bonus": day3_bonus, "sector_ch": _sec_ch,
             "vol_ratio": round(_vol_ratio, 3) if _vol_ratio is not None else None,
             "volRatio": round(_vol_ratio, 3) if _vol_ratio is not None else None,
             "vol_bonus": _vol_bonus, "vol_tag": _vol_tag}

    # 2026-09-30 宝哥令（二次改版）：高白信号链 = 日线三买 → 30分K一笔 → 5分回调段成段(≥3笔)+盘整背驰
    # （恢复 9-25 口径的三级别嵌套，退出 9-27 的30分三买底分型核心；组件全部现成函数）
    if not day3_ok:
        return {**_base, "pass": False, "grade": "wait",
                "reason": f"高白✓(20日涨停{zt20}次/最长连板{_ml}{('·断板反包' if _fb else '')}{'·' + xy_board if xy_board else ''}) | 等日线三买"}

    # 日线三买顶分型日期（5分/30分回调段起点）
    try:
        top_date = str(df_day["date"].iloc[int(top.x)])[:10] if (top is not None and hasattr(top, "x")) else ""
    except Exception:  # noqa: BLE001
        top_date = ""

    # ① 30分K一笔（日线三买之后30分至少走出一笔下行）
    pen_ok, pen_cnt, pen_msg = _m30_single_pen(df_m30, res_m30, top_date)
    if not pen_ok:
        return {**_base, "pass": False, "grade": "wait",
                "reason": f"高白✓(20日涨停{zt20}次/最长连板{_ml}{('·断板反包' if _fb else '')}{'·' + xy_board if xy_board else ''}) | 日线三买✓ | {pen_msg} → 等30分K一笔"}
    m60_msg = f"{pen_msg}（等5分背驰确认）"

    # ② 5分钟回调段成段（≥3笔）+ 盘整背驰 = 5分钟级别介入点
    try:
        df_m5 = fetcher.get_minute_data(code, period="m5", count=800)
        res_m5 = analyze(df_m5, period="m5") if df_m5 is not None and len(df_m5) >= 100 else None
    except Exception:  # noqa: BLE001
        res_m5 = None
    if res_m5 is None:
        return {**_base, "pass": False, "grade": "wait",
                "reason": f"高白✓(20日涨停{zt20}次/最长连板{_ml}{('·断板反包' if _fb else '')}{'·' + xy_board if xy_board else ''}) | 日线三买✓ | {m60_msg} | 5分数据不足 → 等下一轮扫描"}
    m5_ok, pens_n, div_kind, m5_msg = _m5_segment_divergence(df_m5, res_m5, top_date)
    _res_head = f"高白✓(20日涨停{zt20}次/最长连板{_ml}{('·断板反包' if _fb else '')}{'·' + xy_board if xy_board else ''}) | 日线三买✓ | {m60_msg} | {m5_msg}"
    result = {**_base, "m30_type": "B", "m60_msg": m60_msg, "m5_msg": m5_msg,
              "m5_pens": pens_n, "m5_div": div_kind}
    if m5_ok:
        result.update({"pass": True, "grade": "actionable"})
        result["reason"] = f"{_res_head} → 可介入(5分盘整背驰)"
        result["advice"] = (f"B型·超短：{div_kind}背驰 → 可买入；"
                            f"T+5快打（第6个交易日无条件出场）；止损=底分型低点×0.99")
    else:
        result.update({"pass": False, "grade": "wait"})
        result["reason"] = f"{_res_head} → 等5分回调成段+背驰"
    return result


def screen_gaobai(date: Optional[str] = None, max_results: int = 30) -> Dict[str, Any]:
    """累计追踪池版（2026-09-13）：读池 + 并入当日新连板 → 全池检测 → 写回。"""
    _proxy_env()
    t0 = time.time()
    warnings: List[str] = []

    # ① 近期涨停池（近10交易日全量，含断板反包/反复涨停）
    new_items = fetch_recent_zt_pool(days=10, date=date)
    # ② 累计池合并
    doc = load_track_pool()
    tracked = doc.get("pool", [])
    if not tracked and not new_items:
        return {"source": "dsa_gaobai", "strategy": "gaobai", "candidates": [],
                "pool_count": 0, "warnings": ["累计池与涨停池均为空"]}
    pool = merge_into_pool(tracked, new_items)
    warnings.append(f"累计池 {len(tracked)} 只 + 近期涨停池 {len(new_items)} 只（近10交易日·含断板反包）→ 合并 {len(pool)} 只")

    actionable: List[Dict[str, Any]] = []
    wait: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    surviving: List[Dict[str, Any]] = []
    day_buys_new: List[Dict[str, Any]] = []  # 2026-09-16 首次形成日线买点的通报队列
    for item in pool[: GAOBAI_PARAMS["max_candidates"] * 6]:
        try:
            r = check_gaobai(item["code"], item["name"], item.get("lianban", 0), in_pool=True)
            if r is None:
                continue
            # 2026-09-14 修复：合并池记录字段（涨停次数/最高连板）到结果，候选池表格才能正确显示
            r["lianban"] = item.get("lianban") or r.get("lianban") or 0
            r["max_lianban"] = item.get("max_lianban") or item.get("lianban") or r.get("lianban") or 0
            r["zt_count"] = item.get("zt_count") or 0
            if r.get("gain_20d") is None and item.get("gain_20d") is not None:
                r["gain_20d"] = item.get("gain_20d")
            # 2026-09-30 宝哥令：删5板接刀降级限制——等待的是日线三买买点，跟涨停高度无关
            # （原回测结论：5板接刀r5=0.82%/胜率48%，但那是高位追板场景，非三买等回调；仅保留新鲜度展示）
            _mx = int(r.get("max_lianban") or 0)
            _dz = str(item.get("last_zt_date") or "")
            _fresh = None
            if _dz[:8].isdigit():
                try:
                    import datetime as _dt
                    _fresh = (_dt.date.today() - _dt.date(int(_dz[:4]), int(_dz[4:6]), int(_dz[6:8]))).days
                except Exception:
                    _fresh = None
            r["zt_fresh_days"] = _fresh
            if r.get("pass") and _fresh is not None:
                _ftxt = ("涨停新鲜✓≤5日（L2被打6.6%）" if _fresh <= 5
                         else f"距上次涨停{_fresh}日⚠️（6-20日L2被打率18%）" if _fresh <= 20
                         else f"涨停陈旧{_fresh}日⚠️（期望衰减）")
                r["reason"] = (r.get("reason") or "") + f" | {_ftxt}"
                r["advice"] = (r.get("advice") or "") + f"；{_ftxt}"

            if r.get("pass") and r.get("grade") == "actionable":
                actionable.append(r)
                # 2026-09-21 修复：曾标 dropped 的票恢复可介入时必须翻案（否则永远留在淘汰态）
                item["status"] = "actionable"
                item["note"] = (("日三买✓ " + str((r.get("day_buy") or {}).get("date", ""))
                                 + " | " if r.get("day_ok") else "") + (r.get("reason") or ""))[:80]
            elif r.get("grade") == "wait":
                wait.append(r)
                item["status"] = "wait"
                # 2026-09-16 宝哥要求：首次检出日线买点 → 进通报队列（持久化 flag 防重复）
                if r.get("day_ok") and not item.get("day_buy_flagged"):
                    item["day_buy_flagged"] = True
                    _dbi = r.get("day_buy") or {}
                    day_buys_new.append({"code": r["code"], "name": r["name"],
                                         "date": _dbi.get("date", ""), "low": _dbi.get("low"),
                                         "lianban": r.get("lianban") or 0})
                item["note"] = (("日三买✓ " + str((r.get("day_buy") or {}).get("date", ""))
                                 + " | " if r.get("day_ok") else "") + (r.get("reason") or ""))[:80]
            else:
                rejected.append(r)
                item["status"] = "dropped"
                item["note"] = (r.get("reason") or "")[:80]
                item["last_seen"] = time.strftime("%Y-%m-%d")
                item["last_check"] = time.strftime("%Y-%m-%d %H:%M")
                # 2026-09-21 宝哥令：日线三买是第一条件——结构性非三买（跌破起涨位/
                # 回踩过深）直接移出累计池，不再挂着候补（中百集团案例）
                if not any(k in (r.get("reason") or "") for k in ("非三买", "跌破")):
                    surviving.append(item)
                continue
            item["last_seen"] = time.strftime("%Y-%m-%d")
            item["last_check"] = time.strftime("%Y-%m-%d %H:%M")
            surviving.append(item)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{item['code']}: {exc}")
            surviving.append(item)   # 异常保留在池中，下次再查
        time.sleep(0.25)

    def _to_cand(c: Dict[str, Any], i: int, cat: str) -> Dict[str, Any]:
        _vb = float(c.get("vol_bonus") or 0)
        # 2026-09-29 宝哥令：每只候选必须带对应ETF（不管是否共振都显示）
        try:
            from src.services.sector_chan_service import _etfs_for_stock as _es, _ETF_NAME as _en
            # 2026-09-29 宝哥令：高白=概念映射ETF（炒作逻辑），非行业——传 prefer_concept=True
            _ef = _es(c["code"], prefer_concept=True) or []
            from src.services.sector_chan_service import etf_display_name as _dn
            _ec = str(_ef[0])[-6:] if _ef else ""
            _enm = _dn(_ef[0]) if _ef else ""
        except Exception:
            _ec, _enm = "", ""
        c["etf_code"] = _ec
        c["etf_name"] = _enm
        _db = float(c.get("day3_bonus") or 0)
        # 2026-09-29 宝哥令（沪深300口径回测终版）：高白共振/断板反包不加分，只保留展示；
        # 大盘共振（沪深300 MA60）同样保留展示不加分——宝哥自行观察共振关系一段时间
        _res_flag = bool(c.get("res"))
        _fb_flag = bool(c.get("fanbao"))
        _xy_txt = c.get("xy_board") or ""
        _bonus_new = 10 if _fb_flag else 0   # 9-29：共振退出加分，仅留断板反包+10
        # 2026-09-26 夜修（宝哥：风险列 unknown）：引擎规则风险标签（高白口径）
        _rf: List[str] = []
        _vt = c.get("vol_tag") or ""
        # 2026-09-30 宝哥令：删5板高位接刀风险标签（同上，非高位追板场景）
        _fr = c.get("zt_fresh_days")
        if isinstance(_fr, (int, float)) and _fr > 20:
            _rf.append(f"涨停陈旧{int(_fr)}日")
        # 2026-09-27 审计修正：无警示应为"低"（与 day 池低/中/高一致），原实现全池最低"中"
        # 2026-11-06 修正：前端只认英文枚举(high/medium/low)，中文会被渲染成"待评估"
        _rl = "high" if _rf else "low"
        return {
            "rank": i + 1, "code": c["code"], "name": c["name"],
            "score": round(c["lianban"] * 20 + (70 if cat == "actionable" else 30) + _vb + _db + _bonus_new, 2),
            "screen_score": round(c["lianban"] * 20 + (70 if cat == "actionable" else 30) + _vb + _db + _bonus_new, 2),
            "reason": c.get("reason", ""),
            "price": c.get("price"), "change_pct": c.get("change_pct"),
            "industry": c.get("industry") or "",
            "lianban": c["lianban"], "gain_20d": c.get("gain_20d"),
            "max_lianban": c.get("max_lianban") or c.get("lianban") or 0,
            "zt_count": c.get("zt_count") or 0,
            "theme": c.get("theme"), "advice": c.get("advice", ""),
            "category": cat, "grade": cat,
            "day_msg": c.get("day_msg"), "m60_msg": c.get("m60_msg"),
            "m5_msg": c.get("m5_msg"), "m5_pens": c.get("m5_pens"),
            "sector_ch": c.get("sector_ch"),
            # 2026-09-25 宝哥令：高白候选带共振/大盘状态（前端芯片+合规排序+打印共用）
            "res": etf_resonance(c["code"], time.strftime("%Y-%m-%d"), pre_days=3, post_days=2, level="m30", prefer_concept=True) or "",
            "mkt_bull": bool((market_ma60_state() or {}).get("bull")),
            "vol_ratio": c.get("vol_ratio"),
            "volRatio": c.get("vol_ratio"),
            "vol_tag": c.get("vol_tag"),
            "risk_level": _rl,
            "riskLevel": _rl,
            "risk_flags": _rf,
            "riskFlags": _rf,
            # 2026-11-06 补风险摘要：前端详情页读 r.riskSummary，没值整段不渲染
            "risk_summary": ("；".join(_rf) if _rf
                             else "未见放量/大幅偏离/高位回撤风险标记"),
            "riskSummary": ("；".join(_rf) if _rf
                            else "未见放量/大幅偏离/高位回撤风险标记"),
            "factor_scores": {
                "lianban": c["lianban"] * 20,
                "structure": 70 if cat == "actionable" else 30,
                "theme_heat": ((c.get("theme") or {}).get("heat_score") or 0) * 0.3,
                "chanpineVol": _vb,
                "day3Align": _db,
                "resonance": 0,   # 2026-09-29 宝哥令：共振不加分，纯展示（res/mkt_bull 字段保留）
                "fanbao": 10 if _fb_flag else 0,
            },
            "xy_board": _xy_txt,
            "xyBoard": _xy_txt,
            "etf_code": c.get("etf_code", ""),
            "etf_name": c.get("etf_name", ""),
        }

    # 写回累计池（保留 actionable/wait/dropped；dropped 次日也保留便于观察一天）
    save_track_pool({
        "updated_at": time.strftime("%Y-%m-%d %H:%M"),
        "pool": surviving,
        "dropped_count": len(rejected),
        "all_count": len(pool),
    })

    # 2026-09-19 B型超短出场台账（宝哥定：B型持有≤5交易日，第6天强制淘汰）
    # 新 actionable 且 m30_type=B → 登记 signal_date；跨交易日差异由提醒任务计算
    try:
        _ledger_path = os.path.join(_PROJECT_ROOT, "chan_backtest", "gaobai_b_ledger.json")
        _today = time.strftime("%Y-%m-%d")
        _ledger = json.load(open(_ledger_path, encoding="utf-8")) if os.path.exists(_ledger_path) else {"records": []}
        _known = {(r["code"], r["signal_date"]) for r in _ledger.get("records", [])}
        for c in actionable:
            if c.get("m30_type") == "B" and (c["code"], _today) not in _known:
                _ledger.setdefault("records", []).append({
                    "code": c["code"], "name": c["name"], "signal_date": _today,
                    "entry_hint": c.get("price"), "stop": "底分型低点×0.99",
                    "exit_rule": "T+5收盘·第6交易日无条件出场"})
        json.dump(_ledger, open(_ledger_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception as exc:  # noqa: BLE001
        logger.warning("B型台账写入失败: %s", exc)

    actionable.sort(key=lambda x: -x["lianban"])
    wait.sort(key=lambda x: -x["lianban"])
    # 2026-09-16 宝哥要求：候选池按强弱三档排序——
    # ① 日线买点已成（等次级别入场）② 等日线买点（结构未成）③ 等日线止跌（回踩过深·破位观察）
    tier_day = sorted([r for r in wait if r.get("day_ok")], key=lambda x: -(x.get("lianban") or 0))
    tier_waitbuy = sorted([r for r in wait if not r.get("day_ok")], key=lambda x: -(x.get("lianban") or 0))
    tier_stabilize = sorted(
        [r for r in rejected if any(k in (r.get("reason") or "") for k in ("跌破", "非三买"))],
        key=lambda x: -(x.get("lianban") or 0))
    tier_drop_hard = [r for r in rejected if r not in tier_stabilize]
    # 2026-09-13 宝哥拍板：只有日线三买成立（可介入）才进选股结果；
    # 未出日线三买/结构未成的 → 候选池可视化（candidate_pool），不混入“可买”结果
    # 2026-09-13 21:16：候选池/淘汰名单 → pool_sections（页面底部独立区块，按状态分组表格）；
    # warning 只留一句摘要，不再铺名字；candidates 仍然只含可买（日线三买强制）
    out = [_to_cand(c, i, "actionable") for i, c in enumerate(actionable[:max_results])]
    candidate_pool = [_to_cand(c, i, "pool") for i, c in enumerate((tier_day + tier_waitbuy)[:max_results * 2])]

    pool_sections = []
    if tier_day:
        pool_sections.append({
            "title": f"候选池①·日线结构同向·等30分三买（{len(tier_day)} 只）", "category": "pool",
            "rows": [_to_cand(c, i, "pool") for i, c in enumerate(tier_day)],
        })
    if tier_waitbuy:
        pool_sections.append({
            "title": f"候选池②·观察·等30分三买（{len(tier_waitbuy)} 只）", "category": "pool",
            "rows": [_to_cand(c, i, "pool") for i, c in enumerate(tier_waitbuy)],
        })
    if tier_stabilize:
        pool_sections.append({
            "title": f"等日线止跌（{len(tier_stabilize)} 只）", "category": "pool",
            "rows": [_to_cand(c, i, "pool") for i, c in enumerate(tier_stabilize)],
        })
    if tier_drop_hard:
        pool_sections.append({
            "title": f"已淘汰（{len(tier_drop_hard)} 只）", "category": "dropped",
            "rows": [_to_cand(c, i, "dropped") for i, c in enumerate(tier_drop_hard)],
        })
    if tier_day or tier_waitbuy or tier_stabilize or tier_drop_hard:
        warnings.append(f"候选池：结构同向 {len(tier_day)} · 观察 {len(tier_waitbuy)} · 等日线止跌 {len(tier_stabilize)} · 淘汰 {len(tier_drop_hard)}"
                        "（仅追踪不视为可买，详见页面底部候选池区块）")

    # 2026-09-19 B型超短出场检查（第6交易日强制出场提醒）
    try:
        _ledger_path = os.path.join(_PROJECT_ROOT, "chan_backtest", "gaobai_b_ledger.json")
        if os.path.exists(_ledger_path):
            _lg = json.load(open(_ledger_path, encoding="utf-8"))
            _recs = _lg.get("records", [])
            _trading_days = _trading_day_list()
            _expire, _hold = [], []
            for r in _recs:
                _held = len([d for d in _trading_days if r["signal_date"] <= d <= time.strftime("%Y-%m-%d")]) - 1
                if _held >= 6:
                    _expire.append((r, _held))
                elif _held >= 4:
                    _hold.append((r, _held))
            if _expire:
                warnings.append("🔴 B型超短·已满6交易日·必须出场："
                                + "、".join(f"{r['name']}({r['code']})第{T}日" for r, T in _expire))
            if _hold:
                warnings.append("⏰ B型超短·临近出场(第4-5日)："
                                + "、".join(f"{r['name']}({r['code']})第{T}日" for r, T in _hold))
    except Exception as exc:  # noqa: BLE001
        logger.warning("B型出场检查失败: %s", exc)

    return {
        "source": "dsa_gaobai", "strategy": "gaobai", "market": "cn",
        "run_id": os.urandom(6).hex(),
        "snapshot_count": len(pool), "processed_count": len(pool),
        "candidate_count": len(out),
        "actionable_count": len(actionable), "wait_count": len(wait),
        "rejected_count": len(rejected),
        "pool_total": len(surviving),
        "candidates": out, "candidate_pool": candidate_pool,
        "day_buy_alerts": day_buys_new,
        "pool_sections": pool_sections,
        "pool": pool, "rejected": rejected,
        "warnings": warnings, "elapsed": round(time.time() - t0, 1),
        "gaobai": GAOBAI_PARAMS,
    }


if __name__ == "__main__":
    _date = sys.argv[1] if len(sys.argv) > 1 else None
    res = screen_gaobai(date=_date, max_results=30)
    print(f"累计追踪池: {res.get('pool_total')} 只（含历史入池）")
    print(f"可买(日线三买→30分一笔→5分成段背驰): {res.get('actionable_count')} 只 | 候选池(等日线三买/结构未成): {res.get('wait_count')} 只 | "
          f"走坏: {len(res.get('rejected', []))} 只\n")
    for w in res.get("warnings", []):
        print(f"  [WARN] {w}")
    # 2026-09-16 宝哥要求：首次形成日线买点 → 立即单独通报
    for a in res.get("day_buy_alerts", []):
        print(f"  🆕 日报买点: {a['name']}({a['code']}) 日线出买点 @{a['date']} 回调低点{a['low']} → 等次级别入场点")
    for c in res["candidates"]:
        _res_etf = etf_resonance(c['code'], time.strftime("%Y-%m-%d"), pre_days=3, post_days=2, level="m30", prefer_concept=True)
        _res_tag = f" ★共振ETF:{_res_etf}" if _res_etf else " 共振✗"
        print(f"  [可买·日线三买✓] {c['name']}({c['code']}) {c['lianban']}板 20日{c.get('gain_20d')}%{_res_tag}")
        print(f"    {c['reason']}")
        # 2026-09-21 宝哥令：可买股附带对应板块缠论结构
        if c.get("sector_ch"):
            print(f"    [板块] {c['sector_ch']}")
        # 2026-09-24 宝哥令：共振要带推理——板块状态+为何共振/不共振
        _sec_expl = (c.get('sector_ch') or '')
        if _res_etf:
            print(f"    [共振] ✓ 成立：关联ETF({_res_etf})近7交易日内出现日线买点，板块与个股同步发动")
            _nar2 = narrative_concept_of(_res_etf)
            if _nar2:
                print(f"    [🎯叙事候选] 命中概念【{_nar2}】——弯道超车叙事候选，重点跟踪！")
        else:
            _expl = (_sec_expl.split("近期信号")[0][:80]) if _sec_expl else "板块无缠论数据"
            print(f"    [共振] ✗ 不成立：板块状态={_expl}；关联ETF近7日无新买点，板块未同步发动")
    if res.get("candidate_pool"):
        print(f"\n--- 候选池（日线买点已成→等日线买点，强弱排序）{len(res['candidate_pool'])} 只 ---")
        for c in res["candidate_pool"][:15]:
            _tag = "日线买点✓" if c.get("day_msg") and "三买" in (c.get("day_msg") or "") else ("日线买点✓" if (c.get("reason") or "").startswith("日线三买") else "等日线",)
            _tag = _tag[0] if isinstance(_tag, tuple) else _tag
            print(f"  [{_tag}] {c['name']}({c['code']}) {c['lianban']}板: {c['reason']}")
    if res.get("rejected"):
        print(f"\n--- 剔除 {len(res['rejected'])} 只 ---")
        for r in res["rejected"][:10]:
            print(f"  {r['name']}({r['code']}): {r.get('reason')}")
