# -*- coding: utf-8 -*-
"""盘中实时情绪 service（2026-12-21 宝哥令：盘中要实时指引，不做"收盘定稿"哲学）。

数据源：
  ① 涨停池 push2ex（复用 market_sentiment_service，盘中实时涨停数/连板/最高板/晋级率/情绪态）
  ② 东财 push2 ulist 指数扩展字段：f104 上涨家数 / f105 下跌家数 / f106 平盘 / f6 成交额（沪 1.000001 + 深 0.399001）
缓存 45 秒（盘中高频轮询不锤接口）；任何一路失败 fail-open（对应字段 None + errors 列表），不 500。
口径：盘中快照——所有数字是"此刻"，收盘后定稿看 /summary 复盘口径。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from typing import Any, Dict, List, Optional

from src.services import market_sentiment_service

logger = logging.getLogger(__name__)

_PROXY = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
_ULIST_URL = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
              "&secids=1.000001,0.399001&fields=f12,f14,f6,f104,f105,f106")
_CACHE: Dict[str, Any] = {"ts": 0.0, "payload": None}
_CACHE_TTL = 45.0


def _fetch(cache_ttl: float = _CACHE_TTL, force: bool = False) -> Optional[Dict[str, Any]]:
    """盘中快照（涨跌家数/成交额 + 涨停池情绪）。失败字段置 None。"""
    global _CACHE
    now = time.time()
    if not force and _CACHE["payload"] and now - _CACHE["ts"] < cache_ttl:
        return _CACHE["payload"]

    errors: List[str] = []
    breadth: Dict[str, Any] = {"up": None, "down": None, "flat": None,
                               "amount_sh": None, "amount_sz": None, "amount_total": None}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(_PROXY))
        opener.addheaders = [("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"),
                             ("Referer", "https://quote.eastmoney.com/")]
        raw = json.loads(opener.open(_ULIST_URL, timeout=15).read().decode("utf-8", "ignore"))
        items = ((raw.get("data") or {}).get("diff") or [])
        amt_sh = amt_sz = 0.0
        up = down = flat = 0
        for it in items:
            code = str(it.get("f12") or "")
            a = float(it.get("f6") or 0)  # 成交额（元）
            u = int(it.get("f104") or 0); dn = int(it.get("f105") or 0); fl = int(it.get("f106") or 0)
            if code == "000001":
                amt_sh, up, down, flat = a, u, dn, fl
            elif code == "399001":
                amt_sz = a
                up += u; down += dn; flat += fl
        breadth.update({"up": up, "down": down, "flat": flat,
                        "amount_sh": round(amt_sh / 1e8, 0), "amount_sz": round(amt_sz / 1e8, 0),
                        "amount_total": round((amt_sh + amt_sz) / 1e8, 0)})
    except Exception as e:
        errors.append(f"breadth: {type(e).__name__}: {str(e)[:80]}")

    senti: Optional[Dict[str, Any]] = None
    try:
        senti = market_sentiment_service.market_sentiment_state(use_cache=False)
    except Exception as e:
        errors.append(f"ztpool: {type(e).__name__}: {str(e)[:80]}")

    payload = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "intraday",
        "note": "盘中快照·实时刷新；收盘口径看复盘页",
        **breadth,
        "zt_count": (senti or {}).get("zt_count"),
        "max_lb": (senti or {}).get("max_lb"),
        "lb_dist": (senti or {}).get("lb_dist"),
        "promo_rate": (senti or {}).get("promo_rate"),
        "top_industries": (senti or {}).get("top_industries"),
        "state": (senti or {}).get("state"),
        "errors": errors,
    }
    _CACHE = {"ts": now, "payload": payload}
    return payload
