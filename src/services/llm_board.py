# -*- coding: utf-8 -*-
"""LLM 板块全景看板: 主题热度 + 新闻证据 + 市场环境判定 + LLM 叙事(best-effort).

数据源:
- 东财概念板块(实时快照, 复用 sector_flow_service)
- 板块历史主力资金流(push2his fflow daykline, TOP主题才拉)
- 新闻证据(复用 news_radar.fetch_google_news)
- 市场环境(复用 market_mood.review_stats 规则判定)
- LLM 叙事(复用 news_radar._llm_call, 限流时降级为模板文本)
"""
import json
import logging
import os
import threading
import time
from typing import Any, Dict, List

from src.services import market_mood, sector_flow_service
from src.services.news_radar import _llm_call, fetch_google_news

log = logging.getLogger(__name__)

_TTL = 600  # 主题快照缓存 10 分钟(内部含 ~60 次上游调用)
_SNAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_board_snapshot.json")
_ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_board_env.json")
_WATCH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_board_watch.json")
_cache: Dict[str, Any] = {}
_lock = threading.Lock()
_rebuilding = threading.Event()
_env_rebuilding = threading.Event()
_env_cache: Dict[str, Any] = {}
_auto_day = {'date': ''}


def _clamp100(v: float) -> float:
    return max(0.0, min(100.0, v))


# ---------------- 市场环境(规则判定+置信度+LLM叙事) ----------------

def _judge_phase(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """rows: review_stats 升序(>=10日). 规则判定 高潮/反抽/退潮/震荡 + 置信度."""
    if not rows:
        return {"phase": "震荡", "confidence": 0.5, "signals": []}
    latest = rows[-1]
    hist = rows[-6:-1]
    above_now = latest.get("above5_pct") or 0
    above_peak = max((r.get("above5_pct") or 0) for r in hist) if hist else above_now
    above_prev = hist[-1].get("above5_pct") if hist else above_now
    lu, ld = latest.get("limit_up") or 0, latest.get("limit_dn") or 0
    top = latest.get("top") or 0
    amt = latest.get("amount_wan") or 0
    amt_prev = rows[-2].get("amount_wan") if len(rows) > 1 else amt
    amt_ma = latest.get("amt_ma20") or amt

    signals = []  # (名称, 方向: +1多 -1空 0中性)
    signals.append(("高于5日线 %.0f%%" % above_now, 1 if above_now > 60 else (-1 if above_now < 35 else 0)))
    if above_peak - above_now > 25:
        signals.append(("广度自高点回落 %.0f→%.0f" % (above_peak, above_now), -1))
    if above_now - above_prev > 10:
        signals.append(("广度急升 +%.0f" % (above_now - above_prev), 1))
    if ld > lu:
        signals.append(("跌停%d>涨停%d" % (ld, lu), -1))
    elif lu > ld * 3:
        signals.append(("涨停%d>>跌停%d" % (lu, ld), 1))
    if top >= 5:
        signals.append(("连板高度%d" % top, 1))
    if amt > amt_ma * 1.15:
        signals.append(("放量 %.2f万亿" % amt, 1))
    elif amt < amt_ma * 0.85:
        signals.append(("缩量 %.2f万亿" % amt, -1))

    score = sum(s[1] for s in signals)
    if above_now >= 75 and score >= 3:
        phase = "高潮"
    elif above_peak - above_now > 25 or (ld > lu and above_now < 50):
        phase = "退潮"
    elif above_now < 40 and (above_now - min((r.get("above5_pct") or 0) for r in hist) > 15 if hist else False):
        phase = "反抽"
    elif score >= 2:
        phase = "强势"
    elif score <= -2:
        phase = "退潮"
    else:
        phase = "震荡"
    conf = round(0.5 + 0.4 * min(1, abs(score) / max(1, len(signals))), 2)
    return {"phase": phase, "confidence": conf,
            "signals": ["%s(%s)" % (n, "+" if d > 0 else ("-" if d < 0 else "0")) for n, d in signals]}


_NARR_CACHE: Dict[str, Any] = {}


def _env_snapshot(rows: List[Dict[str, Any]], use_llm: bool = True) -> Dict[str, Any]:
    """构建市场环境快照(规则判定+LLM叙事), 供落盘."""
    judge = _judge_phase(rows)
    latest = rows[-1]
    # LLM 叙事(缓存30分钟)
    narr = _NARR_CACHE.get(judge["phase"])
    if narr and time.time() - narr["ts"] < 1800:
        judge["narrative"] = narr["text"]
    elif use_llm:
        tail = rows[-10:]
        facts = "; ".join(
            "%s 涨停%s/跌停%s 最高板%s 5日线上占比%s%% 额%s万亿" %
            (r["date"][5:], r.get("limit_up"), r.get("limit_dn"), r.get("top"),
             r.get("above5_pct"), r.get("amount_wan")) for r in tail)
        prompt = ("你是A股市场情绪分析师。以下是近10个交易日复盘数据：%s。"
                  "当前规则判定为「%s」。请用120字以内中文，按时间顺序叙述情绪演变并给出"
                  "当前阶段结论，语气克制，不构成投资建议。" % (facts, judge["phase"]))
        text = None
        try:
            text = _llm_call(prompt, "你是严谨的A股市场情绪分析师。", max_tokens=400)
        except Exception as e:
            log.warning("llm narrative failed: %s", str(e)[:80])
        if not text:
            text = ("近10日：涨停均值%d家/跌停均值%d家，最高板%d，当前高于5日线占比%.0f%%，"
                    "成交额%.2f万亿。规则判定「%s」。" % (
                        sum(r.get("limit_up") or 0 for r in tail) // max(1, len(tail)),
                        sum(r.get("limit_dn") or 0 for r in tail) // max(1, len(tail)),
                        max(r.get("top") or 0 for r in tail),
                        latest.get("above5_pct") or 0, latest.get("amount_wan") or 0,
                        judge["phase"]))
        judge["narrative"] = text
        _NARR_CACHE[judge["phase"]] = {"ts": time.time(), "text": text}
    else:
        judge["narrative"] = None
    latest_view = {k: latest.get(k) for k in
                   ("date", "limit_up", "limit_dn", "top", "above5_pct", "amount_wan",
                    "b3", "b4", "b5", "up", "down")}
    return {"ok": True, "as_of": latest.get("date"), "generated_at": time.time(),
            **judge, "latest": latest_view}


def get_market_env(use_llm: bool = True, force: bool = False) -> Dict[str, Any]:
    rows = market_mood.get_review_stats(limit=30)
    if not rows:
        return {"ok": False, "reason": "no review-stats (run backfill)"}
    # 内存缓存 10 分钟; force 时跳过读缓存直接后台重建
    c = _env_cache.get("env")
    now = time.time()
    if c and not force and now - c.get("generated_at", 0) < _TTL:
        return dict(c, refreshing=False)
    stale = _env_load()
    if stale:
        # force=手动刷新 / 快照日期落后于最新复盘日期=每日自动 → 后台重建, 立即返回旧数据
        need = force or stale.get("as_of") != rows[-1].get("date")
        if need and not _env_rebuilding.is_set():
            _env_rebuilding.set()
            threading.Thread(target=_env_rebuild_async, daemon=True).start()
        return dict(stale, refreshing=_env_rebuilding.is_set())
    env = _env_snapshot(rows, use_llm)
    with _lock:
        _env_cache["env"] = env
    _env_save(env)
    return dict(env, refreshing=False)


def _env_load():
    try:
        with open(_ENV_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _env_save(env):
    try:
        with open(_ENV_FILE, "w", encoding="utf-8") as f:
            json.dump(env, f, ensure_ascii=False)
    except Exception:
        pass


def _env_rebuild_async():
    try:
        rows = market_mood.get_review_stats(limit=30)
        if rows:
            env = _env_snapshot(rows, True)
            with _lock:
                _env_cache["env"] = env
            _env_save(env)
            log.info("llm_board market_env rebuilt in background")
    except Exception as e:
        log.warning("env rebuild failed: %s", str(e)[:100])
    finally:
        _env_rebuilding.clear()


# ---------------- 主题热度 ----------------

def _theme_snapshot(top: int = 20, with_news: bool = True) -> Dict[str, Any]:
    snap = sector_flow_service._load("concept")
    source = snap.get("source", "em")
    boards = [b for b in snap["items"] if isinstance(b.get("main_net"), (int, float))][:top + 15]
    ths3 = sector_flow_service._ths_flow3("concept") if source == "ths" else None
    # 3日主力净流入: EM源走逐板块历史; THS降级源直接用3日列
    themed: List[Dict[str, Any]] = []
    for b in boards[:top]:
        if source == "ths":
            # THS 降级源: akshare 的 3日变体解析有 bug(列数不匹配), 用今日净额近似
            f3 = (ths3 or {}).get(b.get("name"))
            if f3 is None:
                f3 = (b.get("main_net") or 0) / 1e8
        else:
            code = b.get("code")
            try:
                hist = sector_flow_service.get_sector_history(code, days=4)
                f3 = sum(r["main_net_yi"] or 0 for r in (hist.get("rows") or [])[-3:])
            except Exception:
                f3 = (b.get("main_net") or 0) / 1e8
        themed.append({"code": b.get("code"), "name": b.get("name"), "pct": b.get("pct"),
                       "main_net_yi": round((b.get("main_net") or 0) / 1e8, 2),
                       "flow3_yi": round(f3, 2),
                       "up": b.get("up_count"), "down": b.get("down_count")})
    if not themed:
        return {"ts": time.time(), "themes": []}
    f3s = [t["flow3_yi"] for t in themed]
    f3min, f3max = min(f3s), max(f3s)
    for t in themed:
        flow_score = (t["flow3_yi"] - f3min) / (f3max - f3min) * 100 if f3max > f3min else 50
        pct_score = _clamp100((t.get("pct") or 0) * 20)
        ud = (t.get("up") or 0) + (t.get("down") or 0)
        pop_score = (t.get("up") or 0) / ud * 100 if ud else 50
        t["heat"] = round(flow_score * 0.5 + pct_score * 0.25 + pop_score * 0.25, 1)
    themed.sort(key=lambda t: t["heat"], reverse=True)
    for t in themed:
        align = 1 if ((t["flow3_yi"] > 0) == ((t.get("pct") or 0) > 0)) else 0
        ud = (t.get("up") or 0) - (t.get("down") or 0)
        t["confidence"] = int(_clamp100(40 + 25 * align + (15 if ud > 0 else 0)
                                        + 15 * abs(t["heat"] - 50) / 50))

    # 新闻证据 + LLM 理由(TOP12 才做, 控制上游调用量)
    for t in themed[:12]:
        try:
            arts = fetch_google_news("%s A股" % t["name"], days=3)[:3]
            if not arts:  # 概念名太泛查不到 → 去后缀放宽到 7 天
                core = (t["name"] or "").replace("概念", "").replace("板块", "")
                if core:
                    arts = fetch_google_news(core, days=7)[:3]
            t["news"] = [a["title"] for a in arts]
        except Exception:
            t["news"] = []
        try:
            news_txt = "；".join(t["news"])[:400]
            prompt = ("概念板块「%s」：今日涨跌%.2f%%，近3日主力净流入%.2f亿，板块内上涨%s家/下跌%s家。"
                      "相关新闻：%s。请用60字以内中文给出该主题近期逻辑理由，只陈述事实与逻辑，不给建议。"
                      % (t["name"], t.get("pct") or 0, t["flow3_yi"], t.get("up"), t.get("down"), news_txt or "无"))
            text = _llm_call(prompt, "你是严谨的A股板块研究员。", max_tokens=200)
            t["reason"] = text or ("近3日主力净流入 %.2f 亿，今日涨跌 %.2f%%。" % (t["flow3_yi"], t.get("pct") or 0))
        except Exception as e:
            log.warning("theme llm failed: %s", str(e)[:80])
            t["reason"] = "近3日主力净流入 %.2f 亿，今日涨跌 %.2f%%。" % (t["flow3_yi"], t.get("pct") or 0)
    return {"ts": time.time(), "themes": themed}


_NOTE = "热度=3日资金流+涨幅+人气合成；站上MA20占比等成分股指标见后续版本"


def _snap_load():
    try:
        with open(_SNAP_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _snap_save(snap):
    try:
        with open(_SNAP_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception:
        pass


def _rebuild_async():
    try:
        snap = _theme_snapshot(top=20)
        with _lock:
            _cache["themes"] = snap
        _snap_save(snap)
        log.info("llm_board themes rebuilt in background")
    except Exception as e:
        log.warning("llm_board rebuild failed: %s", str(e)[:100])
    finally:
        _rebuilding.clear()


def get_themes(top: int = 20, use_llm: bool = True, force: bool = False) -> Dict[str, Any]:
    now = time.time()
    with _lock:
        c = _cache.get("themes")
    if c and now - c["ts"] < _TTL and not force:
        themes = c["themes"]
        return {"ok": True, "count": len(themes), "themes": themes[:top],
                "generated_at": c["ts"], "refreshing": False, "note": _NOTE}

    stale = _snap_load()
    if stale and stale.get("themes"):
        if not _rebuilding.is_set():
            # 每日自动: 磁盘快照是旧交易日盘前数据或超过12小时 → 后台重建
            if time.time() - stale.get("ts", 0) > 12 * 3600:
                _rebuilding.set()
                threading.Thread(target=_rebuild_async, daemon=True).start()
        themes = stale.get("themes", [])
        return {"ok": True, "count": len(themes), "themes": themes[:top],
                "generated_at": stale.get("ts"), "refreshing": _rebuilding.is_set(),
                "note": _NOTE}

    if force and not _rebuilding.is_set():
        # 手动刷新: 后台重建, 立即返回旧数据+refreshing 标记
        _rebuilding.set()
        threading.Thread(target=_rebuild_async, daemon=True).start()
        stale = _snap_load()
        themes = (stale or {}).get("themes", [])
        return {"ok": True, "count": len(themes), "themes": themes[:top],
                "generated_at": (stale or {}).get("ts"), "refreshing": True, "note": _NOTE}
    snap = _theme_snapshot(top=top)
    with _lock:
        _cache["themes"] = snap
    _snap_save(snap)
    themes = snap.get("themes", [])
    return {"ok": True, "count": len(themes), "themes": themes[:top],
            "generated_at": snap.get("ts"), "refreshing": False, "note": _NOTE}


# ---------------- 关注/观察池 ----------------

def _watch_load() -> List[Dict[str, Any]]:
    try:
        with open(_WATCH_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _watch_save(items: List[Dict[str, Any]]):
    try:
        with open(_WATCH_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)
    except Exception:
        pass


def _themes_lookup() -> Dict[str, Dict[str, Any]]:
    with _lock:
        snap = _cache.get("themes")
    if not snap:
        snap = _snap_load() or {}
    return {t.get("name"): t for t in (snap.get("themes") or [])}


def watch_list() -> Dict[str, Any]:
    items = _watch_load()
    cur = _themes_lookup()
    for w in items:
        t = cur.get(w.get("name"))
        w["pct_now"] = t.get("pct") if t else None
        w["pct_since"] = (round((t.get("pct") or 0) - (w.get("watch_pct") or 0), 2)
                          if t and w.get("watch_pct") is not None else None)
    return {"ok": True, "count": len(items), "items": items}


def watch_add(name: str, code: str = "") -> Dict[str, Any]:
    items = _watch_load()
    if not any(w.get("name") == name for w in items):
        t = _themes_lookup().get(name)
        items.append({"name": name, "code": (t or {}).get("code") or code,
                      "watch_date": time.strftime("%Y-%m-%d"),
                      "watch_pct": (t or {}).get("pct")})
        _watch_save(items)
    return watch_list()


def watch_remove(name: str) -> Dict[str, Any]:
    items = [w for w in _watch_load() if w.get("name") != name]
    _watch_save(items)
    return watch_list()
