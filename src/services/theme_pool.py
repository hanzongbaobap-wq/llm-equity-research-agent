# -*- coding: utf-8 -*-
"""主题热点研究池: 概念全池按策略桶分类(复刻 aiwuchuan 主题热点研究池).

桶规则 v1:
- 轮动上行(资金流入+强度共振): 5日资金>0 且 5日涨跌>0     [THS降级: 3日净额>0 且 今日涨>0]
- 回撤但结构未破:              价格5日回撤 但 5日/10日资金仍为正 [THS降级: 今日跌 但 3日净额>0]
- 高位风险(涨幅高+拥挤度高):   5日涨跌 >= +5%                  [THS降级: 今日涨 >= +3%]
- 其他: 不满足以上

数据源: 东财概念 clist 扩展字段 (f66=5日主力 f72=10日主力 f109=3日涨跌 f160=5日涨跌,
字段语义待 EM 恢复后首验) -- EM 封禁时退同花顺概念资金流(1日/3日净额).
注意: 3日资金口径 aiwuchuan 有而 EM clist 无(只有5/10日), v1 用 5日近似展示.
"""
import logging
import time
from typing import Any, Dict, List

from src.services import sector_flow_service
from src.services.sector_flow_service import _em_get

log = logging.getLogger(__name__)

_UA = sector_flow_service._UA
_TTL = 300  # 5 分钟缓存
_CACHE: Dict[str, Any] = {}
_LOCKS = {"themes": __import__("threading").Lock()}

_BUCKETS = [
    ("rotation_up", "轮动上行 · 资金流入+强度共振"),
    ("pullback_intact", "回撤但结构未破"),
    ("high_risk", "高位风险 · 涨幅高+拥挤度高"),
    ("others", "其他 / 观察"),
]

_EM_FIELDS = "f12,f14,f2,f3,f62,f66,f72,f104,f105,f109,f128,f160,f184"


def _yi(v):
    return round(v / 1e8, 2) if isinstance(v, (int, float)) else None


def _load_em_concepts() -> List[Dict[str, Any]]:
    """东财概念全池(扩展字段), 失败返回空."""
    params = {
        "pn": 1, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2, "fid": "f62",
        "fs": "m:90 t:3 f:!50", "fields": _EM_FIELDS,
        "ut": "b2884a393a59ad64002292a3e90d46a5",
    }
    rows: List[Dict[str, Any]] = []
    for pn in (1, 2, 3, 4, 5):  # 概念 ~500, 5 页
        try:
            r = _em_get("https://push2.eastmoney.com/api/qt/clist/get",
                        dict(params, pn=pn), None, 10)
            diff = ((r.json() or {}).get("data") or {}).get("diff") or []
        except Exception as e:
            log.warning("pool EM pn=%d failed: %s", pn, str(e)[:80])
            break
        if not diff:
            break
        for it in diff:
            if not str(it.get("f12") or "").startswith("BK"):
                continue
            rows.append({
                "code": it.get("f12"), "name": it.get("f14"),
                "close": it.get("f2"), "pct": it.get("f3"),
                "fund_today": _yi(it.get("f62")), "fund5": _yi(it.get("f66")),
                "fund10": _yi(it.get("f72")), "chg3": it.get("f109"),
                "chg5": it.get("f160"), "up": it.get("f104"), "down": it.get("f105"),
                "leading": it.get("f128"), "net_pct": it.get("f184"),
            })
        time.sleep(2.0)  # EM WAF 页间限速
    return rows


def _load_ths_concepts() -> List[Dict[str, Any]]:
    """同花顺降级: 今日资金流 + 3日资金流合并(无5日/10日)."""
    import warnings
    warnings.filterwarnings("ignore")
    try:
        import akshare as ak
        d1 = ak.stock_fund_flow_concept()
    except Exception as e:
        log.warning("pool THS failed: %s", str(e)[:80])
        return []
    # 注意: akshare 概念资金流列名是"行业"(复用行业解析器); 3日变体有列错位 bug 不可用
    name_col = "概念" if "概念" in d1.columns else ("行业" if "行业" in d1.columns else None)
    if name_col is None:
        return []

    def fnum(df, row, *cols):
        for c in cols:
            if c in df.columns:
                try:
                    return float(row.get(c))
                except (TypeError, ValueError):
                    pass
        return None

    out = []
    for _, r in d1.iterrows():
        name = str(r.get(name_col) or "").strip()
        if not name:
            continue
        net = fnum(d1, r, "净额")
        out.append({
            "code": "ths_concept_%s" % name, "name": name,
            "close": fnum(d1, r, "当前价"),
            "pct": fnum(d1, r, name_col + "-涨跌幅", "涨跌幅"),
            "fund_today": net, "fund3": None,
            "fund5": None, "fund10": None, "chg3": None, "chg5": None,
            "up": None, "down": None,
            "leading": r.get("领涨股"), "net_pct": None,
        })
    return out


def _classify(rows: List[Dict[str, Any]], em_mode: bool) -> Dict[str, List[Dict[str, Any]]]:
    buckets: Dict[str, List[Dict[str, Any]]] = {k: [] for k, _ in _BUCKETS}
    for r in rows:
        if em_mode:
            chg5, fund5, fund10 = r.get("chg5"), r.get("fund5"), r.get("fund10")
            if chg5 is None:
                buckets["others"].append(r)
                continue
            if chg5 >= 5:
                buckets["high_risk"].append(r)
            elif chg5 < 0 and (fund5 or 0) > 0:
                buckets["pullback_intact"].append(r)
            elif (fund5 or 0) > 0 and chg5 > 0:
                buckets["rotation_up"].append(r)
            else:
                buckets["others"].append(r)
        else:
            pct = r.get("pct")
            fund3 = r.get("fund3") if r.get("fund3") is not None else r.get("fund_today")
            if pct is None:
                buckets["others"].append(r)
                continue
            if pct >= 3:
                buckets["high_risk"].append(r)
            elif pct < 0 and (fund3 or 0) > 0:
                buckets["pullback_intact"].append(r)
            elif (fund3 or 0) > 0 and pct > 0:
                buckets["rotation_up"].append(r)
            else:
                buckets["others"].append(r)
    for k in buckets:
        buckets[k].sort(key=lambda x: (x.get("fund5") or x.get("fund3") or x.get("fund_today") or -1e9),
                        reverse=True)
    return buckets


def get_pool(top_per_bucket: int = 15, force: bool = False) -> Dict[str, Any]:
    with _LOCKS["themes"]:
        c = _CACHE.get("pool")
    if c and not force and time.time() - c["ts"] < _TTL:
        return {**c["data"], "cached": True}

    rows = _load_em_concepts()
    source = "em"
    em_mode = True
    if not rows:
        rows = _load_ths_concepts()
        source = "ths"
        em_mode = False
    buckets = _classify(rows, em_mode) if rows else {k: [] for k, _ in _BUCKETS}
    data = {
        "ok": bool(rows),
        "source": source,
        "total": len(rows),
        "trade_date": time.strftime("%Y-%m-%d"),
        "generated_at": time.time(),
        "note": ("热度桶=5日资金+5日涨跌合成口径 v1; MA20占比/集中度/Top100 为 aiwuchuan 独有字段, 后续版本"
                 if em_mode else
                 "同花顺降级口径: 仅当日资金(akshare 3日变体解析 bug), 无5日/10日与涨跌累计; 东财恢复后自动切换全字段"),
        "buckets": [
            {"key": k, "label": lb, "count": len(buckets[k]),
             "items": buckets[k][:top_per_bucket]}
            for k, lb in _BUCKETS
        ],
    }
    with _LOCKS["themes"]:
        _CACHE["pool"] = {"ts": time.time(), "data": data}
    return data
