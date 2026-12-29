# -*- coding: utf-8 -*-
"""月线EMA21门（2026-12-14 宝哥令）：价格>月线EMA21 才进入后续筛选，否则直接过滤.

数据源：腾讯月K fqkline（qfq 前复权，一次100根≈8年），域名fallback链
       proxy.finance.qq.com → web.ifzq.gtimg.cn → ifzq.gtimg.cn
缓存：磁盘持久缓存 data/monthly_ema21_cache.json，按天增量刷新（月K月频数据，
     每天每票至多1请求），跨策略/跨天复用；网络失败的票当天标记不重试且不误杀。
规则：A股行 price > ema21_m 保留；price<=ema21 或 月K<21根（次新）→ 过滤；
     拉取失败 → 保留（不因网络抖动误杀），计入 degradation。
口径：当月bar的close用快照现价（对齐通达信月线当前bar含现价），EMA21=ewm(span=21)。
"""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

EMA_PERIOD = 21
_UA = {"User-Agent": "Mozilla/5.0 Chrome/126", "Referer": "https://gu.qq.com/"}
_HOSTS = (
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={sym},month,,,100,qfq",
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},month,,,100,qfq",
    "https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},month,,,100,qfq",
)
_CACHE_PATH = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "data", "monthly_ema21_cache.json"))

_disk = {"loaded": False, "data": {}}  # code6 -> {closes:[...], last_ym:int, day:str, failed:bool}
_lock = __import__("threading").Lock()


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def _load_disk():
    if _disk["loaded"]:
        return
    try:
        with open(_CACHE_PATH, encoding="utf-8") as f:
            _disk["data"] = json.load(f)
    except Exception:
        _disk["data"] = {}
    _disk["loaded"] = True


def _save_disk():
    try:
        os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
        tmp = _CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_disk["data"], f, ensure_ascii=False)
        os.replace(tmp, _CACHE_PATH)
    except Exception:
        pass


def _norm_code(raw) -> str | None:
    c = str(raw).strip().lower()
    if c[:2] in ("sh", "sz"):
        c = c[2:]
    return c if len(c) == 6 and c.isdigit() else None


def _fetch_monthly(sym: str):
    for tpl in _HOSTS:
        try:
            r = requests.get(tpl.format(sym=sym), timeout=8, headers=_UA)
            if r.status_code != 200:
                continue
            node = (r.json().get("data") or {}).get(sym) or {}
            rows = node.get("qfqmonth") or node.get("month")
            if not rows:
                continue
            out = []
            for x in rows:
                ym = int(str(x[0]).replace("-", "")[:6])
                out.append((ym, float(x[2])))  # [date, open, close, high, low, ...]
            return out
        except Exception:
            continue
    return None


def _fetch_monthly_sina(code6: str):
    """新浪日K qfq 聚合月收盘（腾讯限流 fallback）。返回 [(ym, close), ...] 或 None."""
    try:
        import akshare as ak
        sym = ("sh" if code6[0] in "569" else "sz") + code6
        df = ak.stock_zh_a_daily(symbol=sym, adjust="qfq")
        if df is None or len(df) < 400:
            return None
        sub = df.tail(800)
        months = {}
        for d, c in zip(sub["date"], sub["close"]):
            months[int(str(d)[:7].replace("-", ""))] = float(c)
        ys = sorted(months)
        return [(y, months[y]) for y in ys]
    except Exception:
        return None


def _ema_last(closes: list[float], period: int = EMA_PERIOD):
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1 - k)
    return e


def apply_monthly_ema_gate(df: pd.DataFrame, *, price_col: str = "price",
                           code_col: str = "code",
                           max_workers: int = 8) -> tuple[pd.DataFrame, str]:
    """仅A股行受门控制；非A股行原样保留。返回 (过滤后df, 说明)."""
    if df.empty or code_col not in df.columns or price_col not in df.columns:
        return df, ""
    codes = df[code_col].astype(str).reset_index(drop=True)
    prices = pd.to_numeric(df[price_col], errors="coerce").reset_index(drop=True)
    a_mask = codes.str.fullmatch(r"(?:sh|sz)?\d{6}")
    if not a_mask.any():
        return df, ""  # 非A股市场（如美股）不适用

    with _lock:
        _load_disk()
    today = _today()
    cur_ym = int(time.strftime("%Y%m"))

    # 需要刷新的票（缓存非今日 → 重拉；月K月频，每票每天至多1请求）
    targets, seen = [], set()
    for raw in codes[a_mask]:
        c6 = _norm_code(raw)
        if not c6 or c6 in seen:
            continue
        seen.add(c6)
        ent = _disk["data"].get(c6)
        if not ent or ent.get("day") != today:
            targets.append(c6)

    if targets:
        def _pull(c6):
            sym = ("sh" if c6[0] in "569" else "sz") + c6  # 5=沪市ETF 6=沪股 9=沪B；0/1/2/3=深市
            rows = _fetch_monthly(sym)
            if not rows:
                rows = _fetch_monthly_sina(c6)  # 2026-12-15：腾讯限流时换新浪日K聚合
            if rows:
                return c6, {"closes": [c for _, c in rows],
                            "last_ym": rows[-1][0], "day": today, "failed": False}
            return c6, {"closes": [], "last_ym": 0, "day": today, "failed": True}
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for c6, ent in ex.map(_pull, targets):
                _disk["data"][c6] = ent
        _save_disk()

    keep = []
    n_below = n_nodata = n_failed = 0
    for raw, price in zip(codes, prices):
        if not _is_a(raw):
            keep.append(True)
            continue
        c6 = _norm_code(raw)
        ent = _disk["data"].get(c6) if c6 else None
        if ent is None or ent.get("failed") or price != price or price <= 0:
            keep.append(False)  # 2026-12-15 宝哥令：拉取失败不再放行——数据缺失=无法证明月线上，宁剔不漏
            n_failed += 1
            continue
        closes = list(ent["closes"])
        if not closes or len(closes) < EMA_PERIOD:
            keep.append(False)  # 次新，无法判定月线趋势
            n_nodata += 1
            continue
        if cur_ym > ent["last_ym"]:
            closes.append(float(price))
        else:
            closes[-1] = float(price)
        e = _ema_last(closes)
        if e is None or float(price) <= e:
            keep.append(False)
            n_below += 1
        else:
            keep.append(True)

    out = df[pd.Series(keep, index=df.index)].reset_index(drop=True)
    note = (f"月线EMA21门: {len(df)}→{len(out)} "
            f"(低于月线{n_below}/次新{n_nodata}/拉取失败剔除{n_failed})")
    return out, note


def _is_a(raw) -> bool:
    c = str(raw).strip().lower()
    if c[:2] in ("sh", "sz"):
        c = c[2:]
    return len(c) == 6 and c.isdigit()
