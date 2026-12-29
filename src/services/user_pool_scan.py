# -*- coding: utf-8 -*-
"""观察池监测（2026-09-10 晚改版）。

只监测 day + week 池（m30 池已废弃）。检测逻辑：
  - 每只股票对应周期（day/week）信号是否确认（出买点=确认）
  - 附扫 30分：是否有可介入买点（day 池看 30分二买/一买，week 池埋伏看日线买点）
  - 大盘：沪深300 日线缠论结构（多/空/震荡）
  - 板块：个股所属行业板块日线缠论结构

用法：
    python src/services/user_pool_scan.py [--print-all]
输出：chan_backtest/user_pool_hits_YYYY-MM-DD_HHMM.json + stdout 摘要
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.services.chan_pine_screen import (  # noqa: E402
    _eval_stock,
    _MAX_AGE,
    _fetch_df,
)
from src.services.sector_chan_service import etf_resonance  # 2026-09-24 宝哥令：板块ETF共振标注（本地，零API）
from src.services.chan_pine_engine import analyze  # noqa: E402
from data_provider.tencent_fetcher import TencentFetcher  # noqa: E402

WATCHLIST_PATH = os.path.join(_PROJECT_ROOT, "chan_backtest", "user_watchlist.json")


# ==================== 2026-09-25 宝哥令：叙事候选概念共振提醒 ====================
_NARRATIVE_MON_PATH = os.path.join(_PROJECT_ROOT, "chan_backtest", "concept_etf_monitor_0925.json")
_NARRATIVE_CACHE = {"mtime": None, "map": {}}


def narrative_concept_of(etf_code: str) -> str:
    """关联ETF命中"弯道超车叙事候选概念"时返回概念名(逗号分隔)，否则空串。零API，文件变更自动重载。"""
    if not etf_code:
        return ""
    try:
        mt = os.path.getmtime(_NARRATIVE_MON_PATH)
    except OSError:
        return ""
    if _NARRATIVE_CACHE["mtime"] != mt:
        try:
            doc = json.load(open(_NARRATIVE_MON_PATH, encoding="utf-8"))
            _NARRATIVE_CACHE["map"] = doc.get("etf_to_concept") or {}
        except Exception:  # noqa: BLE001
            _NARRATIVE_CACHE["map"] = {}
        _NARRATIVE_CACHE["mtime"] = mt
    code6 = str(etf_code)[-6:]
    names = _NARRATIVE_CACHE["map"].get(code6) or []
    return "/".join(names)

_NAME_CODE_CACHE = {}

# 板块名称 → 指数代码（东财行业板块，腾讯可查）
_INDEX_CODE = {
    "sh000300": "沪深300",
}

# 个股行业归属（手动维护常用，缺失不影响主体）
_SECTOR_MAP = {
    "长电科技": "半导体", "华天科技": "半导体", "深科技": "半导体", "电连技术": "半导体",
    "北方华创": "半导体", "中芯国际": "半导体", "澜起科技": "半导体", "全志科技": "半导体",
    "敏芯股份": "半导体", "先锋精科": "半导体", "豪威集团": "半导体",
    "四方股份": "电力设备", "东方电气": "电力设备", "上海电力": "电力", "粤电力A": "电力",
    "凯盛科技": "光伏", "彩虹股份": "面板", "沃特股份": "新材料", "厦门钨业": "有色",
    "豫光金铅": "有色", "山煤国际": "煤炭", "淮北矿业": "煤炭", "中远海控": "航运",
    "肯特股份": "机械设备", "应流股份": "机械设备", "精华制药": "医药", "汉森制药": "医药",
    "卫星化学": "化工", "闰土股份": "化工", "兴业股份": "化工", "南京港": "港口",
    "中兴通讯": "通信", "紫光股份": "通信", "浪潮信息": "通信", "巨人网络": "传媒",
    "昆仑万维": "传媒", "鼎捷数智": "计算机", "领益智造": "消费电子", "新泉股份": "汽车零部件",
    "中科曙光": "计算机", "牧原股份": "农业", "键凯科技": "医药", "海星股份": "电子",
    "爱婴室": "商业零售", "云南铜业": "有色", "沃特股份": "新材料",
}




# ==================== 板块缠论结构（2026-09-18 宝哥新需求：精查显示个股对应板块结构） ====================


# 2026-09-21 宝哥令：板块缠论结构抽到共享服务 sector_chan_service（day池+高白共用，带缓存）
from src.services.sector_chan_service import sector_chan_summary as _sector_chistory_shared


def _sector_chistory(sector_name: str, etf_code: str = None):
    """兼容壳：转调共享服务（支持直传 etf_code）。无匹配ETF/数据失败 → None。"""
    return _sector_chistory_shared(sector_name, etf_code=etf_code) if etf_code else _sector_chistory_shared(sector_name)


def _load_name_code_map() -> dict:
    global _NAME_CODE_CACHE
    if _NAME_CODE_CACHE:
        return _NAME_CODE_CACHE
    idx_path = os.path.join(_PROJECT_ROOT, "data", "cache", "stocks.index.json")
    try:
        with open(idx_path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            for it in data:
                if not isinstance(it, (list, tuple)) or len(it) < 3:
                    continue
                name = str(it[2]).strip()
                code = str(it[1]).strip()
                if name and code and len(code) == 6:
                    _NAME_CODE_CACHE.setdefault(name, code)
        elif isinstance(data, dict):
            items = data.get("stocks", data.get("items", []))
            for it in items:
                name = str(it.get("name", "") or "").strip()
                code = str(it.get("code", "") or "").strip()
                if name and code and len(code) == 6:
                    _NAME_CODE_CACHE.setdefault(name, code)
    except Exception as exc:  # noqa: BLE001
        print(f"[WARN] 股票索引读取失败: {exc}")
    return _NAME_CODE_CACHE


def _resolve(code_or_name: str) -> str:
    s = str(code_or_name).strip()
    if re.fullmatch(r"\d{6}", s):
        return s
    m = _load_name_code_map()
    return m.get(s, "")


def _market_structure(fetcher: TencentFetcher) -> dict:
    """沪深300 日线缠论结构 → 多/空/震荡。"""
    try:
        # 2026-09-10: 沪深300 腾讯代码用 399300（000300/sh000300 均拉不到）
        df = fetcher.get_daily_data("399300", days=426)
        if df is None or df.empty:
            return {"index": "沪深300", "state": "unknown", "detail": "无数据"}
        ev = _eval_stock("399300", df, "day", _MAX_AGE.get("day", 60))
        # 最近卖点
        r = analyze(df, period="day")
        sells = sorted([s for s in r["signals"] if s.kind.endswith("卖")], key=lambda x: -x.x)
        recent_sell = sells[0] if sells else None
        n = len(df)
        if ev:
            state = "偏多"
            detail = f"日线买点 {ev['signal']} @{str(ev['date'])[:10]}"
        elif recent_sell and n - 1 - recent_sell.x <= 5:
            state = "偏空"
            detail = f"日线近期卖点 {recent_sell.kind} @{str(df['date'].iloc[recent_sell.x])[:10]}"
        else:
            state = "震荡"
            detail = "日线无近期买卖点"
        return {"index": "沪深300", "state": state, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        return {"index": "沪深300", "state": "unknown", "detail": str(exc)}


def _sector_basename(name: str) -> str:
    """找行业板块基准指数代码（东财行业板块以 '板块指数' 方式查）。"""
    return _SECTOR_MAP.get(name, "")


def _sector_structure(fetcher: TencentFetcher, name: str) -> dict:
    """个股所属板块缠论结构（用同板块几只样本股聚合代替板块指数，稳定可靠）。"""
    sector = _sector_basename(name)
    if not sector:
        # 2026-09-24 宝哥令：手工映射 miss 时用通达信本地行业源兜底（specgpext.txt，零API）
        code = _resolve(name)
        tdx = None
        if code:
            try:
                from src.services.sector_chan_service import tdx_industry
                tdx = tdx_industry(code)
            except Exception:  # noqa: BLE001
                tdx = None
        if tdx and tdx[0]:
            sector = tdx[0]
            return {"sector": sector, "state": "unknown", "detail": "通达信行业", "etf": tdx[1] or ""}
        return {"sector": "", "state": "unknown", "detail": "未映射板块"}
    # 取同板块样本股（最多3只），用日线买点状态代表板块强弱
    peers = [n for n, s in _SECTOR_MAP.items() if s == sector and n != name][:3]
    if not peers:
        return {"sector": sector, "state": "unknown", "detail": "板块样本不足"}
    buys, sells = 0, 0
    notes = []
    for p in peers:
        code = _resolve(p)
        if not code:
            continue
        try:
            df = _fetch_df(fetcher, code, "day")
            ev = _eval_stock(code, df, "day", _MAX_AGE.get("day", 60))
            if ev:
                buys += 1
                notes.append(f"{p}买")
            else:
                r = analyze(df, period="day")
                if any(s.kind.endswith("卖") for s in r["signals"]):
                    sells += 1
                    notes.append(f"{p}卖")
        except Exception:  # noqa: BLE001
            continue
    if buys > sells:
        state = "偏强"
    elif sells > buys:
        state = "偏弱"
    else:
        state = "中性"
    detail = f"{sector} 板块样本: {'/'.join(notes) if notes else '无信号'}"
    return {"sector": sector, "state": state, "detail": detail}


def _pair_advice(period: str, sig: str, sub: str) -> str:
    """级别配对建议。"""
    if period == "day":
        if sig is None:
            return "—"
        if sig == "一买":
            return "共振一买可入(快)" if sub in ("一买", "类一买") else (
                "30分二买确认可入(稳)" if sub in ("二买", "类二买") else (
                "30分三买/回踩即入" if sub in ("三买",) else "等30分买点"))
        if sig in ("二买", "类二买"):
            return "双二买共振可入" if sub in ("二买", "类二买") else (
                "30分一买共振可入" if sub in ("一买", "类一买") else (
                "30分三买/回踩即入" if sub in ("三买",) else "等30分二买"))
        if sig in ("三买", "类三买"):
            return "30分回踩不破上沿即入" if sub in ("三买", "类三买", "二买", "类二买") else (
                "等30分回踩确认")
        return "—"
    if period == "week":
        if sig is None:
            return "—"
        # 2026-09-11 修复: week 附扫的是 30分（非日线），文案不能写"日线共振"——
        # 30分信号只是次级别先行提示，日线确认才是介入依据（牧原股份误标案例）
        if sub:
            return f"周线{sig}+30分{sub}先行，日线买点待确认·观察"
        return "埋伏中·等日线买点"
    return "—"


_WEEK_STATE_CACHE: Dict[str, Any] = {"date": None, "states": {}}


def _weekly_state(code: str, fetcher: TencentFetcher) -> Optional[Dict[str, Any]]:
    """周线状态（2026-11-13 宝哥令，Martin Luk Stage 2 背景的缠论口径，QCOM 案例验证）：
    抬升↑ = 收于最近周线中枢 ZG 上方（离开/抬升状态，含三买成立或中枢序列抬升）；
    震荡→ = 处于最近中枢内（ZD..ZG 之间）；
    下行↓ = 收于 ZD 下方，或近6周内出现三卖。
    日线买点先触发（选股），周线只作资格赛过滤（顺序宝哥 11-13 确认）。
    进程内按日缓存：每票每扫描日只拉一次周线（API 最小化铁律）。
    """
    today = time.strftime("%Y-%m-%d")
    if _WEEK_STATE_CACHE["date"] != today:
        _WEEK_STATE_CACHE["date"] = today
        _WEEK_STATE_CACHE["states"] = {}
    if code in _WEEK_STATE_CACHE["states"]:
        return _WEEK_STATE_CACHE["states"][code]
    st = None
    try:
        dfw = _fetch_df(fetcher, code, "week")
        if dfw is not None and not dfw.empty and len(dfw) >= 60:
            res = analyze(dfw, period="week")
            centers = res.get("centers") or []
            signals = res.get("signals") or []
            last_close = float(dfw["close"].iloc[-1])
            if not centers:
                st = {"state": "震荡", "detail": "周线无完整中枢"}
            else:
                last = centers[-1]
                bars_last = len(dfw) - 1
                recent_3buy = next((bars_last - s.x for s in signals
                                    if s.kind == "三买" and bars_last - s.x <= 8), None)
                recent_3sell = any(s.kind == "三卖" and bars_last - s.x <= 6 for s in signals)
                n_up = sum(1 for i in range(1, len(centers)) if centers[i].zg > centers[i - 1].zg)
                if last_close < float(last.zd) or recent_3sell:
                    state = "下行"
                elif last_close > float(last.zg):
                    state = "抬升"
                else:
                    state = "震荡"
                det = f"ZG {last.zg:.2f}/ZD {last.zd:.2f}"
                if recent_3buy is not None:
                    det += f" 三买@{recent_3buy}周前"
                if n_up >= 1:
                    det += f" 中枢抬升x{n_up}"
                st = {"state": state, "detail": det}
    except Exception as exc:  # noqa: BLE001
        st = {"state": "?", "detail": f"周线取数失败:{str(exc)[:40]}"}
    _WEEK_STATE_CACHE["states"][code] = st
    return st


def scan_pool(fetcher: TencentFetcher, period: str, names: list, print_all: bool,
              with_sector: bool = True) -> list:
    hits = []
    unknown = []
    for name in names:
        code = _resolve(name)
        if not code:
            unknown.append(name)
            continue
        try:
            df = _fetch_df(fetcher, code, period)
            # 2026-11-04 宝哥令（口径一致）：过期/被拦截买点≠没有买点——day池单列 ⏳ 档显示
            ev = _eval_stock(code, df, period, _MAX_AGE.get(period, 60), expired_ok=(period == "day"))
            if ev and ev.get("expired"):
                hits.append({
                    "name": name, "code": code,
                    "signal": ev["signal"], "date": ev.get("date"),
                    "bars_ago": ev.get("bars_ago", 0), "deviation": ev.get("deviation", 0.0),
                    "score": 0.0, "price": ev.get("price"),
                    "sub_signal": None, "advice": None, "day_signal": None,
                    "sector": None, "sector_ch": None,
                    "_tier_override": "expired",
                    "_expired_reason": ev.get("expired_reason"),
                })
                if print_all:
                    print(f"  [EXPIRED] {name}({code}) {ev['signal']}@{str(ev.get('date',''))[:10]} 距{ev.get('bars_ago')}根 偏离{ev.get('deviation',0)*100:+.1f}% | {ev.get('expired_reason')}")
                continue
            # 2026-09-18 买点失效降级：被后续卖出信号否定的买点不进 T1/T2
            if ev and ev.get("invalidated"):
                if print_all:
                    print(f"  [INVALIDATED] {name}({code}) {ev['signal']}@{ev.get('date')} 被{ev.get('invalidated_by')}@{ev.get('invalidated_date')}否定 → 降级")
                hits.append({
                    "name": name, "code": code,
                    "signal": ev["signal"], "date": ev.get("date"),
                    "bars_ago": ev.get("bars_ago", 0), "deviation": 0.0,
                    "score": 0.0, "price": None,
                    "sub_signal": None, "advice": None, "day_signal": None,
                    "sector": None,
                    "_tier_override": "invalidated",
                    "_invalidated_by": ev.get("invalidated_by"),
                    "_invalidated_date": ev.get("invalidated_date"),
                })
                continue
            sub_sig = None
            day_sig = None
            if ev:
                try:
                    if period == "week":
                        # 2026-09-11 宝哥要求：week 池先查日线确认（关键），
                        # 日线无买点 → 直接"埋伏中"不再查 30分（省请求防超时）；
                        # 日线确认了才查 30分找介入点
                        df_day = _fetch_df(fetcher, code, "day")
                        ev_day = _eval_stock(code, df_day, "day", 15)  # 收紧窗口15根≈3周
                        day_sig = ev_day["signal"] if ev_day else None
                        if day_sig:
                            df_sub = _fetch_df(fetcher, code, "m30")
                            ev_sub = _eval_stock(code, df_sub, "m30", _MAX_AGE.get("m30", 40))
                            sub_sig = ev_sub["signal"] if ev_sub else None
                    else:
                        df_sub = _fetch_df(fetcher, code, "m30")
                        ev_sub = _eval_stock(code, df_sub, "m30", _MAX_AGE.get("m30", 40))
                        sub_sig = ev_sub["signal"] if ev_sub else None
                except Exception:  # noqa: BLE001
                    sub_sig = None
            advice = _pair_advice(period, ev["signal"] if ev else None,
                                  sub_sig if period != "week" else day_sig) if ev else None
            # 2026-09-21 宝哥令：选出的股配对应板块缠论结构（板块K取不到用对应ETF）
            sector = _sector_structure(fetcher, name) if with_sector else None
            _sec_ch = _sector_chistory((sector or {}).get("sector"),
                                        etf_code=(sector or {}).get("etf") or None) if sector else None
            if ev:
                # 2026-09-24 宝哥令：板块ETF共振标注（本地ETF买点表，零API）
                # 2026-09-26 修复: 共振锚定买点形成日(当时窗口口径)
                # 2026-09-28 宝哥令升级：共振保鲜期=3天（衰减回测 0-1天77.9%/2-3天72.1%/
                # 6-7天63.6%跌破基线）→ 锚=今天，过期买点自动掉出窗口 → res空 → 前端显示×
                import datetime as _dt_res
                _res = etf_resonance(code, _dt_res.date.today().isoformat(), pre_days=3, post_days=2) or None
                hits.append({
                    "name": name, "code": code,
                    "signal": ev["signal"], "date": ev["date"],
                    "bars_ago": ev["bars_ago"], "deviation": ev["deviation"],
                    "score": ev["score"], "price": ev["price"],
                    "elastic_tag": ev.get("elastic_tag", ""),
                    "elastic_bonus": ev.get("elastic_bonus", 0.0),
                    "rise": ev.get("rise"), "dd_now": ev.get("dd_now"),
                    "res": _res,
                    "sub_signal": sub_sig, "advice": advice, "day_signal": day_sig,
                    "sector": sector, "sector_ch": _sec_ch,
                    "week_state": _weekly_state(code, fetcher) if period == "day" else None,
                })
                if print_all:
                    sec_txt = f" | 板块:{sector['state']}" if sector else ""
                    if period == "week":
                        info = f" | 日线:{day_sig if day_sig else '未确认'} | 30分:{sub_sig if sub_sig else '-'}"
                    else:
                        info = f" | 30分:{sub_sig}" if sub_sig else ""
                    print(f"  [CONFIRMED] {name}({code}) {ev['signal']} @{str(ev['date'])[:10]} 距{ev['bars_ago']}根 偏离{ev['deviation']*100:+.1f}%"
                          + info + f" → {advice}" + sec_txt)
            else:
                if print_all:
                    print(f"  [pending] {name}({code}) 无已确认买点")
        except Exception as exc:  # noqa: BLE001
            print(f"  [ERR] {name}({code}): {exc}")
        time.sleep(0.2)
    if unknown:
        print(f"  [WARN] 无法解析名称: {', '.join(unknown)}")
    return hits


def _rank_day_hits(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """day 池可操作性排序（2026-09-11 宝哥要求：按板块强度+信号强度综合排序分档）。

    评分 = 信号匹配分 + 偏离分 + 板块分 + 题材分：
      - 信号匹配分：双共振/一买共振 30；二买确认(稳) 25；回踩即入 20；等30分 0
      - 偏离分：max(0, 20 - |偏离%|*2)，偏离越小越高
      - 板块分：偏强 10，中性 5，偏弱 0
      - 题材分：heat_score*0.1（封顶 10）

    分档：
      🥇 第一梯队：有30分信号 且 偏离<3% 且 (板块偏强 或 题材热度>=60)
      🥈 第二梯队：有30分信号但未达第一梯队
      👀 观察：无30分信号
    """
    def _match_score(advice: str) -> float:
        if not advice or advice == "—":
            return 0.0
        if "共振" in advice or "确认" in advice:
            return 30.0
        if "回踩" in advice:
            return 20.0
        if "即入" in advice:
            return 20.0
        return 0.0

    def _sector_score(sec) -> float:
        if not sec:
            return 5.0  # 无板块信息按中性
        state = sec.get("state", "")
        return 10.0 if state == "偏强" else 5.0 if state == "中性" else 0.0

    for h in hits:
        # 2026-09-18 买点失效降级：被卖出信号否定的买点 → 强制降为 invalidated 档（不进 T1/T2）
        if h.get("_tier_override") == "expired":
            h["_tier"] = "expired"
            h["_rank_score"] = -90.0
            continue
        if h.get("_tier_override") == "invalidated":
            h["_tier"] = "invalidated"
            h["_rank_score"] = -100.0
            continue
        dev = abs(h.get("deviation") or 0) * 100
        heat = float((h.get("theme") or {}).get("heat_score") or 0)
        m = _match_score(h.get("advice") or "")
        dev_s = max(0.0, 20.0 - dev * 2.0)
        sec_s = _sector_score(h.get("sector"))
        th_s = min(10.0, heat * 0.1)
        h["_rank_score"] = round(m + dev_s + sec_s + th_s, 2)
        has_sub = bool(h.get("sub_signal"))
        # 2026-09-25 宝哥定稿（十二轮回测收官）：直接进口径——
        # T1 = 二买 × 板块ETF共振（必需门票，3日胜率65%）；确认后直接进，等回调已证伪(-2.30%)
        # T2 = 二买无共振（期望+1.21% vs 共振+2.8%，稀缺就等板块发动）
        # 一买 → watch（双口径垫底）；三买 → watch（只属高白池）
        sig = h.get("signal") or ""
        _res = h.get("res")
        if sig == "二买":
            if _res:
                h["_tier"] = "T1"
                h["_rank_score"] = round(h["_rank_score"] + 30.0, 2)  # 共振门票
            else:
                h["_tier"] = "T2"
        elif sig == "一买":
            h["_tier"] = "watch"
        elif sig == "三买":
            h["_tier"] = "watch"
        elif has_sub:
            h["_tier"] = "T2"
        else:
            h["_tier"] = "watch"

    # 2026-11-13 宝哥令：周线状态过滤（Stage 2 背景口径）——日线买点先触发，周线作资格赛
    # 下行↓ → watch（行尾标禁入原因）；震荡→ → T1 降 T2；抬升↑ → 保持并标注
    for h in hits:
        if h.get("_tier_override"):
            continue  # 已被失效/过期降档的不重复处理
        ws = h.get("week_state") or {}
        wst = ws.get("state")
        if wst == "下行":
            h["_tier"] = "watch"
            h["_week_reason"] = f"周线下行·禁入（{ws.get('detail', '')}）"
        elif wst == "震荡" and h.get("_tier") == "T1":
            h["_tier"] = "T2"
            h["_week_reason"] = f"周线震荡·T1降T2（{ws.get('detail', '')}）"

    hits.sort(key=lambda h: ({"T1": 0, "T2": 1, "invalidated": 2, "expired": 3, "watch": 4}[h["_tier"]], -h["_rank_score"]))
    return hits


def _print_day_tiered(hits: List[Dict[str, Any]]) -> None:
    """三档输出 day 池（2026-09-11 新增）。"""
    tiers = {"T1": "🥇 第一梯队（二买×板块ETF共振，确认后直接进·最易走出）",
             "T2": "🥈 第二梯队（二买无共振/周线信号·等板块发动，谨慎参与）",
             "watch": "👀 观察（一买降级/三买属高白/无30分确认）",
             "invalidated": "⛔ 买点失效（被卖出信号否定，禁入）",
             "expired": "⏳ 过期/被拦截买点（有买点但超3根新鲜度闸/归一不放行/偏离超限/假二买破前低·仅供TV目测，禁入）"}
    for tier in ("T1", "T2", "watch", "invalidated", "expired"):
        grp = [h for h in hits if h["_tier"] == tier]
        if not grp:
            continue
        print(f"\n{tiers[tier]}（{len(grp)} 只）")
        for h in grp:
            sec = (h.get("sector") or {})
            sec_txt = f"[{sec.get('sector') or '?'}·{sec.get('state') or '?'}]" if sec else ""
            th = (h.get("theme") or {})
            th_txt = f"题材{th.get('topic')}{th.get('heat_score')}" if th else ""
            etag = h.get("elastic_tag") or ""
            rise = h.get("rise")
            dd = h.get("dd_now")
            el_txt = f" 弹性[{etag}]" if etag else ""
            if rise is not None:
                el_txt += f"(涨{rise:+.1f}%/回撤{dd:+.1f}%)" if dd is not None else ""
            _res = h.get("res")
            res_txt = " ★共振ETF:" + str(_res) if _res else (" 共振✗" if _res == "" else "")
            ws = h.get("week_state") or {}
            wk_txt = f" 周{ws['state']}" if ws.get("state") else ""
            print(f"  {h['name']}({h['code']}) 日{h['signal']}"
                  + (f"+30分{h['sub_signal']}" if h.get("sub_signal") else "")
                  + f" 偏离{h.get('deviation',0)*100:+.1f}% 分{h.get('_rank_score')} {sec_txt}{th_txt}{el_txt}{res_txt}{wk_txt}")
            if tier == "expired":
                print(f"    → {h.get('_expired_reason') or '-'}（仅供TV目测）")
            else:
                print(f"    → {h.get('advice')}")
            if h.get("_week_reason"):
                print(f"    [周线] {h['_week_reason']}")
            # 2026-09-18 宝哥新需求：T1/T2 逐条附板块缠论结构（板块K取不到用对应ETF）
            # 2026-09-21 扩展：不再只限 T1，T2 也带（用共享服务的缓存防重复拉数）
            if tier in ("T1", "T2"):
                sec_name = (sec.get("sector") or "") if sec else ""
                etf = (sec.get("etf") or "") if sec else ""
                ch = h.get("sector_ch") or _sector_chistory(sec_name, etf_code=etf or None) if (sec_name or etf) else None
                if ch:
                    print(f"    [板块] {ch}")
                else:
                    print(f"    [板块] {sec_name or '未知'} 无匹配ETF/取数失败")
                # 2026-09-24 宝哥令：共振要带推理——板块缠论状态+为何共振/不共振，不能只给结论
                _res = h.get("res")
                if _res:
                    print(f"    [共振] ✓ 成立：关联ETF({_res})近5交易日内出现日线买点，板块与个股同步发动")
                    _nar = narrative_concept_of(_res)
                    if _nar:
                        print(f"    [🎯叙事候选] 命中概念【{_nar}】——弯道超车/遥遥领先叙事候选，重点跟踪！")
                elif _res == "":
                    _expl = (ch.split("近期信号")[0][:80] + "…") if ch else (f"{sec_name} 板块无近期买点")
                    print(f"    [共振] ✗ 不成立：板块缠论状态=" + _expl.rstrip("…") + "；关联ETF近5日无新买点，板块未同步发动，只靠个股弹性")


def _record_day_market_health(hits: List[Dict[str, Any]], pool_total: int) -> None:
    """清单扩张/收缩=市场健康度（2026-11-13 宝哥令，Martin Luk 同款思路）。

    每次扫描把 T1/T2/watch/invalidated/expired 各档数目追加到
    chan_backtest/scan_health_history.jsonl，并与近20个扫描日对比：
    可操作候选(T1+T2)的20日分位 <25%=收缩(降仓防守) / >75%=扩张(可进攻) / 其余中性。
    参考系=自己的历史扫描数据，不引入外部数据；任何异常不影响扫描主流程。
    """
    try:
        tiers = ("T1", "T2", "watch", "invalidated", "expired")
        counts = {t: sum(1 for h in hits if h.get("_tier") == t) for t in tiers}
        cand = counts["T1"] + counts["T2"]
        hist_path = os.path.join(_PROJECT_ROOT, "chan_backtest", "scan_health_history.jsonl")
        os.makedirs(os.path.dirname(hist_path), exist_ok=True)
        hist = []
        if os.path.exists(hist_path):
            with open(hist_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            hist.append(json.loads(line))
                        except Exception:
                            pass
        # 同日多次扫描只保留最后一条，防止单日重复扫描加权分位
        by_date: Dict[str, Dict[str, Any]] = {}
        for r in hist:
            by_date[str(r.get("date"))] = r
        today = time.strftime("%Y-%m-%d")
        past = [r for d, r in sorted(by_date.items()) if d != today][-20:]
        rec = {"date": today, "ts": time.strftime("%Y-%m-%d %H:%M"), "pool": pool_total, "cand": cand}
        rec.update(counts)
        with open(hist_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if len(past) < 5:
            print(f"\n  [健康度] 可操作候选(T1+T2) {cand} 只 ｜ 历史样本不足({len(past)}次)，累计≥5个扫描日后出分位")
            return
        vals = sorted(int(r.get("cand", 0)) for r in past)
        below = sum(1 for v in vals if v < cand)
        ties = sum(1 for v in vals if v == cand)
        pct = (below + 0.5 * ties) / len(vals) * 100
        if len(set(vals)) == 1 and vals[0] == cand:
            state = "➡️ 中性（与历史持平）"
        elif pct < 25:
            state = "📉 收缩（候选稀缺，降仓防守）"
        elif pct > 75:
            state = "📈 扩张（机会充沛，可进攻）"
        else:
            state = "➡️ 中性（正常节奏）"
        med = vals[len(vals) // 2]
        print(f"\n  [健康度] 可操作候选(T1+T2) {cand} 只 ｜ 近20次中位 {med} ｜ 分位 {pct:.0f}% → {state}")
    except Exception as exc:  # 健康度记录绝不能影响扫描主流程
        print(f"  [健康度] 记录失败(不影响扫描): {exc}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--print-all", action="store_true")
    args = parser.parse_args()

    with open(WATCHLIST_PATH, encoding="utf-8") as f:
        wl = json.load(f)
    pools = wl["pools"]
    fetcher = TencentFetcher()

    # 大盘结构
    market = _market_structure(fetcher)
    print(f"===== 大盘 {market['index']}: {market['state']}（{market['detail']}） =====")

    result = {"updated_at": wl.get("updated_at"),
              "scanned_at": time.strftime("%Y-%m-%d %H:%M"),
              "market": market, "pools": {}}
    for period in ("day", "week"):
        names = pools.get(period, [])
        if not names:
            continue
        print(f"===== {period} 池（{len(names)} 只） =====")
        hits = scan_pool(fetcher, period, names, args.print_all)
        if period == "day":
            # 2026-09-11: day 池按可操作性综合排序 + 三档输出
            hits = _rank_day_hits(hits)
            _print_day_tiered(hits)
            # 2026-11-13 宝哥令：清单扩张/收缩=市场健康度（记录+分位播报）
            _record_day_market_health(hits, len(names))
        result["pools"][period] = {"total": len(names), "hits": hits}
        print(f"\n  → {len(hits)}/{len(names)} 信号确认\n")

    out_dir = os.path.join(_PROJECT_ROOT, "chan_backtest")
    out_path = os.path.join(out_dir, f"user_pool_hits_{time.strftime('%Y-%m-%d_%H%M')}.json")
    os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print(f"详情: {out_path}")


if __name__ == "__main__":
    main()