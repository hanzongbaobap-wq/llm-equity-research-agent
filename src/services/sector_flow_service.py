# -*- coding: utf-8 -*-
"""行业行情服务: 东财板块(行业+概念)实时涨跌+主力资金流快照, 内存缓存 60s.

数据源: push2.eastmoney.com clist (fs=m:90 t:2 行业 / m:90 t:3 概念), 走 Clash 代理。
"""
import logging
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests

log = logging.getLogger(__name__)

try:
    from curl_cffi import requests as _cffi  # 浏览器 TLS 指纹库
except ImportError:
    _cffi = None

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126"}
_px = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
_BASE = "https://push2.eastmoney.com/api/qt/clist/get"
_HOSTS = [_BASE, "https://push2delay.eastmoney.com/api/qt/clist/get"]  # 主备域名
_TTL = 60  # seconds
_EM_FAIL_SEC = 600  # EM 全路径失败后记 10 分钟, 期间直接走降级源(避免每 60s 重烧 4 路超时)

_cache: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_em_fail_until = 0.0  # EM 不可用截止时间戳(模块级)

_FS = {"industry": "m:90 t:2 f:!50", "concept": "m:90 t:3 f:!50"}
_FIELDS = "f12,f14,f2,f3,f62,f104,f105,f128,f136,f184,f124"


def _em_get(url: str, params: Dict[str, Any], proxies: Optional[Dict[str, str]], timeout: float):
    """EM 请求: curl_cffi edge 指纹优先(EM WAF 杀 python-OpenSSL/BoringSSL默认/chrome 指纹,
    放行 edge/safari/firefox 指纹与 schannel), 失败退 requests 真直连.
    查询串统一 urlencode(quote_plus): 与历史 requests 编码一致, 确保服务端 fs 过滤生效."""
    qs = urlencode(params)
    full = url + ("?" + qs if qs else "")
    if _cffi is not None:
        try:
            return _cffi.get(full, timeout=timeout, proxies=proxies,
                             impersonate="edge101", headers=_UA)
        except Exception:
            pass
    sess = requests.Session()
    sess.trust_env = False
    return sess.get(full, timeout=timeout, proxies=proxies, headers=_UA)


def _fetch_page(kind: str, pn: int, pz: int = 100) -> List[Dict[str, Any]]:
    params = {
        "pn": pn, "pz": pz, "po": 1, "np": 1, "fltt": 2, "invt": 2,
        "fid": "f62", "fs": _FS[kind], "fields": _FIELDS,
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    last_err = None
    attempts = []
    for host in _HOSTS:
        attempts.append((host, None))      # 直连优先(curl_cffi edge 指纹可过 EM WAF)
        attempts.append((host, _px))       # 代理兜底
    for host, px in attempts:
        try:
            r = _em_get(host, params, px, 8)
            diff = ((r.json() or {}).get("data") or {}).get("diff") or []
            out = []
            for it in diff:
                if not str(it.get("f12") or "").startswith("BK"):
                    continue  # 偶发混入非板块行(如 GC001), 保险过滤
                out.append({
                    "code": it.get("f12"),
                    "name": it.get("f14"),
                    "close": it.get("f2"),
                    "pct": it.get("f3"),
                    "main_net": it.get("f62"),            # 主力净流入(元)
                    "up_count": it.get("f104"),
                    "down_count": it.get("f105"),
                    "main_net_pct": it.get("f184"),        # 主力净占比%
                    "leading": it.get("f128"),             # 领涨股
                    "leading_pct": it.get("f136"),
                    "ts": it.get("f124"),
                })
            if out:
                return out
        except Exception as e:  # ProxyError/超时/JSON 异常均重试
            last_err = e
            time.sleep(1.0)
    log.warning("EM clist %s pn=%d failed: %s", kind, pn, str(last_err)[:120])
    return []


_THS_WEB = {
    "industry": ("http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/%d/ajax/1/", "板块"),
    "concept": ("http://q.10jqka.com.cn/gn/index/field/addtime/order/desc/page/%d/ajax/1/", "概念名称"),
}


def _ths_v_cookie() -> Dict[str, str]:
    """同花顺 v-cookie(akshare 内置 ths.js 生成), 翻页 ajax 必需."""
    try:
        import py_mini_racer
        from akshare.stock_feature.stock_board_concept_ths import _get_file_content_ths
        ctx = py_mini_racer.MiniRacer()
        ctx.eval(_get_file_content_ths("ths.js"))
        return {"v": ctx.call("v")}
    except Exception as e:
        log.warning("ths v-cookie failed: %s", str(e)[:60])
        return {}


def _load_ths_web(kind: str) -> List[Dict[str, Any]]:
    """同花顺板块行情页直抓: 板块/涨跌幅/上涨家数/下跌家数/领涨股(每页50, v-cookie 翻页取全)。"""
    try:
        import io as _io
        import pandas as pd
    except Exception as e:
        log.warning("ths_web %s pandas missing: %s", kind, str(e)[:60])
        return []
    url_tpl, name_col = _THS_WEB.get(kind, _THS_WEB["industry"])
    cookies = _ths_v_cookie()
    out = []
    for page in (1, 2, 3):
        try:
            r = requests.get(url_tpl % page, timeout=10, headers=_UA, cookies=cookies)
            r.encoding = "gbk"
            df = max(pd.read_html(_io.StringIO(r.text)), key=len)
        except Exception as e:
            log.warning("ths_web %s p%d failed: %s", kind, page, str(e)[:70])
            break
        if df is None or not len(df):
            break
        for _, row in df.iterrows():
            name = str(row.get(name_col) or "").strip()
            if not name or name in ("None", "nan"):
                continue

            def fcol(c, _row=row):
                try:
                    v = _row.get(c)
                    return float(v) if v is not None and str(v) != "--" else None
                except (TypeError, ValueError):
                    return None

            up, down = fcol("上涨家数"), fcol("下跌家数")
            lead = str(row.get("领涨股") or "").strip()
            out.append({
                "name": name,
                "close": fcol("最新价"),
                "pct": fcol("涨跌幅(%)"),
                "up_count": int(up) if up is not None else None,
                "down_count": int(down) if down is not None else None,
                "leading": lead or None,
            })
    # 去重(翻页可能有重叠)
    seen, uniq = set(), []
    for w in out:
        if w["name"] in seen:
            continue
        seen.add(w["name"])
        uniq.append(w)
    return uniq


def _load_ths(kind: str) -> List[Dict[str, Any]]:
    """同花顺降级源(东财风控时): 行业=行情页(含涨跌家数)+资金流合并, 概念=资金流. main_net 单位元."""
    import warnings
    warnings.filterwarnings("ignore")
    try:
        import akshare as ak
        if kind == "industry":
            df = ak.stock_fund_flow_industry()
        else:
            df = ak.stock_fund_flow_concept()
    except Exception as e:
        log.warning("THS %s failed: %s", kind, str(e)[:100])
        return []
    name_col = "行业" if "行业" in df.columns else ("概念" if "概念" in df.columns else None)
    if name_col is None:
        return []

    def fnum(row, *cols):
        for c in cols:
            if c in df.columns:
                try:
                    return float(row.get(c))
                except (TypeError, ValueError):
                    pass
        return None

    flow_rows: List[Dict[str, Any]] = []
    for _, r in df.iterrows():
        name = r.get(name_col)
        if not name:
            continue
        net_yi = fnum(r, "净额")
        inflow = fnum(r, "流入资金")
        outflow = fnum(r, "流出资金")
        # 净占比近似: 净额/(流入+流出), 口径≠东财主力净占比, 降级期间参考
        pct_proxy = (round(net_yi / (inflow + outflow) * 100, 2)
                     if None not in (net_yi, inflow, outflow) and (inflow + outflow) > 0 else None)
        flow_rows.append({
            "code": "ths_%s_%s" % (kind, name),
            "name": name,
            "close": fnum(r, "当前价"),
            "pct": fnum(r, name_col + "-涨跌幅", "涨跌幅"),
            "main_net": net_yi * 1e8 if net_yi is not None else None,  # 亿→元, 对齐 EM 口径
            "up_count": None, "down_count": None, "main_net_pct": pct_proxy,
            "leading": r.get("领涨股"),
            "leading_pct": fnum(r, "领涨股-涨跌幅"),
            "ts": None, "source": "ths",
        })

    # 并入同花顺行情页(涨跌家数/领涨股); 网页失败则退回纯资金流
    web = _load_ths_web(kind)
    if not web:
        return flow_rows
    import re as _re

    def _key(s):
        return _re.sub(r"[及ⅡⅢ（）()\s]", "", s or "")

    flow_by_key = {_key(f["name"]): f for f in flow_rows}
    out: List[Dict[str, Any]] = []
    for w in web:
        f = flow_by_key.get(_key(w["name"]))
        out.append({
            "code": "ths_%s_%s" % (kind, w["name"]),
            "name": w["name"],
            "close": w.get("close") if w.get("close") is not None else (f or {}).get("close"),
            "pct": w.get("pct") if w.get("pct") is not None else (f or {}).get("pct"),
            "main_net": (f or {}).get("main_net"),
            "up_count": w.get("up_count"),
            "down_count": w.get("down_count"),
            "main_net_pct": (f or {}).get("main_net_pct"),
            "leading": w.get("leading") or (f or {}).get("leading"),
            "leading_pct": (f or {}).get("leading_pct"),
            "ts": None, "source": "ths",
        })
    seen = {_key(r["name"]) for r in out}
    for f in flow_rows:
        if _key(f["name"]) not in seen:
            out.append(f)
    return out


def _ths_flow3(kind: str) -> Dict[str, float]:
    """同花顺 3日净额映射 {板块名: 亿}, 给 llm_board 用。"""
    import warnings
    warnings.filterwarnings("ignore")
    try:
        import akshare as ak
        if kind == "industry":
            df = ak.stock_fund_flow_industry(symbol="3日")
        else:
            df = ak.stock_fund_flow_concept(symbol="3日")
    except Exception as e:
        log.warning("THS flow3 %s failed: %s", kind, str(e)[:100])
        return {}
    name_col = "行业" if "行业" in df.columns else ("概念" if "概念" in df.columns else None)
    if name_col is None or "净额" not in df.columns:
        return {}
    out = {}
    for _, r in df.iterrows():
        try:
            out[r.get(name_col)] = float(r.get("净额"))
        except (TypeError, ValueError):
            pass
    return out


def _disk_path() -> str:
    import os
    return os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "data", "sector_flow_last_good.json")


def _save_disk(kind: str, snap: Dict[str, Any]) -> None:
    """最近一次成功拉取落盘（重启/晚间 WAF 拒连时展示最近好数据，不再全—）。"""
    import json, os
    try:
        dp = _disk_path()
        os.makedirs(os.path.dirname(dp), exist_ok=True)
        obj: Dict[str, Any] = {}
        if os.path.exists(dp):
            try: obj = json.load(open(dp, encoding="utf-8"))
            except Exception: obj = {}
        obj[kind] = {"ts": snap["ts"], "source": snap.get("source"), "items": snap["items"]}
        tmp = dp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f: json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, dp)
    except Exception as e:
        log.warning("sector_flow disk save %s: %s", kind, str(e)[:80])


def _load_disk(kind: str) -> Optional[Dict[str, Any]]:
    import json, os
    try:
        dp = _disk_path()
        obj = json.load(open(dp, encoding="utf-8"))
        e = obj.get(kind)
        if e and e.get("items"):
            return {"ts": e["ts"], "items": e["items"], "source": e.get("source") or "em"}
    except Exception:
        pass
    return None


def _load(kind: str) -> Dict[str, Any]:
    with _lock:
        c = _cache.get(kind)
        if c and time.time() - c["ts"] < _TTL:
            return c
    global _em_fail_until
    rows: List[Dict[str, Any]] = []
    if time.time() >= _em_fail_until:
        # 行业~86 / 概念~500; 第1页失败就不烧后续页(降级提速关键)
        p1 = _fetch_page(kind, 1)
        if p1:
            rows = list(p1)
            for pn in (2, 3):
                time.sleep(2.0)  # EM WAF 对突发敏感, 页间限速
                more = _fetch_page(kind, pn)
                if not more:
                    break
                rows.extend(more)
        if not rows:
            _em_fail_until = time.time() + _EM_FAIL_SEC
            log.warning("EM clist %s 全路径失败, %ds 内直接走降级源", kind, _EM_FAIL_SEC)
    source = "em"
    if not rows:
        rows = _load_ths(kind)  # 东财风控降级源
        source = "ths"
    if not rows:
        # 两源都失败: 有旧缓存就用旧缓存，否则报错
        with _lock:
            stale = _cache.get(kind)
        if stale:
            log.warning("sector_flow %s: using stale cache", kind)
            return stale
        disk = _load_disk(kind)
        if disk:
            age_h = (time.time() - disk["ts"]) / 3600.0
            log.warning("sector_flow %s: using disk last-good (age %.1fh)", kind, age_h)
            with _lock:
                _cache[kind] = disk
            return disk
        raise RuntimeError("东财+同花顺板块数据均拉取失败（网络/风控），请稍后重试")
    # dedup by code, sort by main_net desc
    seen: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r["code"]:
            seen[r["code"]] = r
    items = sorted(seen.values(), key=lambda x: (x.get("main_net") or -1e18), reverse=True)
    snap = {"ts": time.time(), "items": items, "source": source}
    with _lock:
        _cache[kind] = snap
    _save_disk(kind, snap)  # 2026-12-21 盘中实时：成功快照落盘，晚间/重启不再全—
    return snap


def get_sectors(kind: str = "industry",
                pct_min: Optional[float] = None, pct_max: Optional[float] = None,
                flow_min: Optional[float] = None, flow_max: Optional[float] = None,
                q: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
    """板块列表+统计卡+快速筛选。kind=industry|concept。"""
    snap = _load(kind)
    items = snap["items"]

    def _match(it: Dict[str, Any]) -> bool:
        pct = it.get("pct")
        if isinstance(pct, (int, float)):
            if pct_min is not None and pct < pct_min:
                return False
            if pct_max is not None and pct > pct_max:
                return False
        elif pct_min is not None or pct_max is not None:
            return False
        mn = it.get("main_net")
        if isinstance(mn, (int, float)) and flow_min is not None and mn / 1e8 < flow_min:
            return False
        if isinstance(mn, (int, float)) and flow_max is not None and mn / 1e8 > flow_max:
            return False
        if flow_min is not None and not isinstance(mn, (int, float)):
            return False
        if q and q not in (it.get("name") or ""):
            return False
        return True

    filtered = [it for it in items if _match(it)]
    shown = filtered[:limit]
    for it in shown:
        mn = it.get("main_net")
        it["main_net_yi"] = round(mn / 1e8, 2) if isinstance(mn, (int, float)) else None
        ts = it.get("ts")
        it["update_time"] = time.strftime("%H:%M", time.localtime(ts)) if ts else None
    stats = {
        "total": len(items),
        "filtered": len(filtered),
        "source": snap.get("source", "em"),
        "up": sum(1 for it in items if isinstance(it.get("pct"), (int, float)) and it["pct"] > 0),
        "down": sum(1 for it in items if isinstance(it.get("pct"), (int, float)) and it["pct"] < 0),
        "avg_pct": round(sum(it["pct"] for it in items if isinstance(it.get("pct"), (int, float)))
                         / max(1, sum(1 for it in items if isinstance(it.get("pct"), (int, float)))), 2),
        "as_of": time.strftime("%Y-%m-%d %H:%M", time.localtime(snap["ts"])),
    }
    return {"kind": kind, "stats": stats, "items": shown}


def get_flow_rank(kind: str = "industry", n: int = 10) -> Dict[str, Any]:
    """资金流向分布: 净流入 TOP n + 净流出 TOP n (柱状图/饼图用)。"""
    snap = _load(kind)
    items = [it for it in snap["items"] if isinstance(it.get("main_net"), (int, float))]
    inflow = sorted(items, key=lambda x: x["main_net"], reverse=True)[:n]
    outflow = sorted(items, key=lambda x: x["main_net"])[:n]
    fmt = lambda it: {"name": it.get("name"), "main_net_yi": round(it["main_net"] / 1e8, 2),
                      "pct": it.get("pct")}
    return {"kind": kind,
            "inflow": [fmt(x) for x in inflow],
            "outflow": [fmt(x) for x in outflow]}


def get_sector_history(code: str, days: int = 10) -> Dict[str, Any]:
    """板块历史资金流(日K级): f62 走 secid 接口。"""
    secid = ("90." + code) if not code.startswith(("90.",)) else code
    params = {"secid": secid, "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f53,f54,f55,f56",
              "klt": "101", "lmt": days, "ut": "b2884a393a59ad64002292a3e90d46a5"}
    last_err = None
    for host in ("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",):
        for attempt in range(2):
            try:
                r = _em_get(host, params, _px, 10)
                klines = ((r.json() or {}).get("data") or {}).get("klines") or []
                out = []
                for line in klines:
                    p = line.split(",")
                    out.append({"date": p[0], "main_net_yi": round(float(p[1]) / 1e8, 2) if p[1] not in ("-", "") else None})
                return {"code": code, "rows": out}
            except Exception as e:
                last_err = e
                time.sleep(0.6)
    log.warning("sector history %s failed: %s", code, str(last_err)[:120])
    return {"code": code, "rows": []}
