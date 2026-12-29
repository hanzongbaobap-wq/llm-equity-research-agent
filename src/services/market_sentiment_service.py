# -*- coding: utf-8 -*-
"""市场情绪仪表盘 L1（2026-11-24 宝哥令：涨停温度计接进 DSA 大盘状态维度）。

数据源：东财涨停池 push2ex API（公开结构化，走 Clash 代理）。
L1 范围：涨停数 / 连板高度分布 / 最高板 / 行业聚合 Top / 晋级率 / 情绪周期状态。
限制：炸板池/跌停池为盘中接口（盘后清零）——炸板数后续用盘中定时抓取补全（L2）。
状态阈值 v0 为定性基线未回测（注释标注，防过拟合——参数后续用回测校准）。

接入：chan_pine_screen 选股提示 `🌡️ 情绪：…`；服务挂掉不影响选股主链（上层 try/except）。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
_UT = "7eea3edcaed734bea9cbfc24409ed989"
_ZT_URL = "https://push2ex.eastmoney.com/getTopicZTPool?ut=%s&dpt=wz.ztzt&Pageindex=0&pagesize=1000&date=%%s"
_CACHE: Dict[str, Any] = {"key": None, "ts": 0.0, "payload": None}
_CACHE_TTL = 600  # 同一交易日 10 分钟缓存，选股一轮只拉一次

# 情绪状态阈值（v0 定性基线，未回测——后续用历史涨停池数据校准）
def _state_of(zt_count: int, max_lb: int) -> str:
    if zt_count <= 20 and max_lb <= 3:
        return "退潮/冰点"
    if zt_count <= 40:
        return "分歧/震荡"
    if zt_count > 60 or max_lb >= 6:
        return "高潮/活跃"
    return "发酵"


def _fetch_zt_pool(date_compact: str) -> List[Dict[str, Any]]:
    """拉取指定交易日涨停池全量（date_compact=YYYYMMDD）。

    ⚠ 接口硬要求：必须带 sort 参数（如 sort=fbt:asc），缺失时返回空池（tc=None）。
    """
    url = ("https://push2ex.eastmoney.com/getTopicZTPool?ut=" + _UT +
           "&dpt=wz.ztzt&Pageindex=0&pagesize=1000&sort=fbt%3Aasc&date=" + date_compact)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(_PROXY))
    opener.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")]
    data = json.loads(opener.open(url, timeout=20).read().decode("utf-8", "ignore"))
    node = data.get("data") or {}
    return list(node.get("pool") or [])


def _industry_top(pool: List[Dict[str, Any]], top: int = 3) -> List[str]:
    """行业聚合 Top N（涨停池 hybk 字段）——题材排行 L1。"""
    cnt: Dict[str, int] = {}
    for p in pool:
        ind = str(p.get("hybk") or "").strip()
        if ind:
            cnt[ind] = cnt.get(ind, 0) + 1
    return [f"{k}{v}只" for k, v in sorted(cnt.items(), key=lambda kv: -kv[1])[:top]]


def market_sentiment_state(trade_date: Optional[str] = None, use_cache: bool = True) -> Optional[Dict[str, Any]]:
    """市场情绪状态（涨停池口径）。

    返回 dict：zt_count/max_lb/lb_dist/promo_rate/top_industries/state/quote，
    数据不可用时返回 None（上层容错，不影响选股主链）。
    """
    global _CACHE
    import datetime as _dt

    d = trade_date or _dt.date.today().strftime("%Y%m%d")
    prev = (_dt.datetime.strptime(d, "%Y%m%d") - _dt.timedelta(days=1)).strftime("%Y%m%d")
    key = d
    if use_cache and _CACHE.get("key") == key and time.time() - _CACHE.get("ts", 0) < _CACHE_TTL:
        return _CACHE.get("payload")

    pool = _fetch_zt_pool(d)
    if not pool:
        logger.warning("[sentiment] 涨停池空（%s）", d)
        return None

    lb_dist: Dict[int, int] = {}
    for p in pool:
        lb = int(p.get("lbc") or 1)
        lb_dist[lb] = lb_dist.get(lb, 0) + 1
    max_lb = max(lb_dist) if lb_dist else 0

    # 晋级率：今日连板≥2 的票数 / 昨日涨停总数（昨日池拉不到则为 None）
    promo_rate = None
    try:
        pool_prev = _fetch_zt_pool(prev)
        if pool_prev:
            lb2 = sum(1 for p in pool if int(p.get("lbc") or 1) >= 2)
            promo_rate = round(lb2 / len(pool_prev) * 100, 1) if pool_prev else None
    except Exception:
        pass

    inds = _industry_top(pool)
    state = _state_of(len(pool), max_lb)
    quote = "🌡️ 情绪：%s（涨停%d/最高%d板/晋级率%s%%/%s）" % (
        state, len(pool), max_lb, ("%.0f" % promo_rate) if promo_rate is not None else "—",
        "、".join(inds) if inds else "行业分散")

    payload = {
        "date": d, "zt_count": len(pool), "max_lb": max_lb,
        "lb_dist": lb_dist, "promo_rate": promo_rate,
        "top_industries": inds, "state": state, "quote": quote,
    }
    _CACHE = {"key": key, "ts": time.time(), "payload": payload}
    return payload
