# -*- coding: utf-8 -*-
"""板块情绪跟踪服务（盘中异动雷达 2026-10-09 宝哥令）。

解决芒果超媒式"板块事件驱动强势票"抓不到的问题：day池管结构票，本服务管情绪票。
三层逻辑：
  ① 板块异动层：今日实时涨停池（东财 getTopicZTPool 一次拉全，毫秒级）→ 行业聚合
     → 异动板块 = 涨停≥3家 或 (最高连板≥2 且 涨停≥2)
  ② 梯队打分层：情绪分 = 涨停家数 + 最高连板×2 + 梯队完整度(有≥2板且有首板 +2)
  ③ 埋伏候选层：前排异动板块 ∩ hotspots.json 热票 → 批量腾讯行情（秒级）
     → 形态：强势回调埋伏（近2日回踩但不破5日线） / 低位未启动（离20日高>10%）

性能设计（宝哥令：点一下就即时更新，不要几分钟）：
  - 涨停池单接口拉全；行业归属用 24h 缓存；K线形态只算热票子集（~40只）且当日缓存；
  - force 刷新 = 重拉涨停池 + 批量行情（腾讯一次请求带全部 code）→ 秒级。
"""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import numpy as np

# 项目根从本文件推导（src/services/ → 上两级）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_PATH = os.path.join(_PROJECT_ROOT, 'chan_backtest', 'sector_momentum.json')

_lock = threading.Lock()
_cache: Dict[str, Any] = {}

_MIN_ZT = 3          # 异动板块门槛：涨停≥3家
_MIN_ZT_WEAK = 2     # 或 最高连板≥2 且 涨停≥2
_TOP_SECTORS = 5     # 埋伏候选只看前5板块
_MAX_CAND = 40       # 埋伏候选最多算40只K线


def _zt_pool_today() -> tuple:
    """今日实时涨停池（盘中=滚动池）。复用 auction_service 封装。返回 (date, pool)。"""
    import datetime as _dt
    from src.services.auction_service import _fetch_zt_pool
    today = _dt.date.today().strftime('%Y%m%d')
    try:
        pool = _fetch_zt_pool(today)
        if pool:
            return today, pool
    except Exception:
        pass
    # 盘前（今日池空）：回退上一交易日
    d = _dt.date.today()
    for _ in range(10):
        d -= _dt.timedelta(days=1)
        try:
            pool = _fetch_zt_pool(d.strftime('%Y%m%d'))
            if pool:
                return d.strftime('%Y%m%d'), pool
        except Exception:
            continue
    return today, []


def _flat_hotspots() -> Dict[str, Any]:
    """hotspots.json → {code: {topic, heat_score, name}}（payload/details/*/stocks 反扁平化）。"""
    _HOT_PATH = os.path.join(_PROJECT_ROOT, 'data', 'alphasift', 'hotspots.json')
    try:
        doc = json.load(open(_HOT_PATH, encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    out: Dict[str, Any] = {}
    details = ((doc.get('payload') or {}).get('details')) if isinstance(doc, dict) else None
    if not isinstance(details, dict):
        return out
    for topic, tinfo in details.items():
        if not isinstance(tinfo, dict):
            continue
        heat = tinfo.get('heat_score') or 0
        for st in (tinfo.get('stocks') or []):
            if not isinstance(st, dict) or not st.get('code'):
                continue
            code = str(st['code'])[-6:]
            out[code] = {'topic': str(topic), 'heat': float(heat or 0),
                         'name': str(st.get('name') or '')}
    return out


def _topic_or_industry_resolver(hotspots: Dict[str, Any]):
    """分类链：hotspots 题材 → 通达信本地映射（零联网100%覆盖，秒回）→ 东财 ulist 批量兑底。
    不用 clist 全市场分页（大分页被风控）；本地映射细颗粒（主营描述），情绪雷达够用。"""
    _UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126'}
    _px = {'http': 'http://127.0.0.1:7897', 'https': 'http://127.0.0.1:7897'}
    _batch: Dict[str, str] = {}

    def _fetch_ulist(codes6):
        import requests as _rq
        secids = ','.join(('1.' if c[0] in '56' else '0.') + c for c in codes6)
        for host in ('https://push2.eastmoney.com', 'https://push2delay.eastmoney.com'):
            for pxs in (_px, None):
                try:
                    r = _rq.get(host + '/api/qt/ulist.np/get',
                                params={'fltt': '2', 'invt': '2', 'fields': 'f2,f12,f14,f100',
                                        'secids': secids, 'np': '1'},
                                timeout=12, proxies=pxs, headers=_UA)
                    diff = ((r.json() or {}).get('data') or {}).get('diff') or []
                    if diff:
                        return {str(x.get('f12'))[-6:]: str(x.get('f100') or '')
                                for x in diff if x.get('f100') and x['f100'] != '-'}
                except Exception:
                    continue
        return {}

    def _resolve(code6: str) -> str:
        from src.services.sector_chan_service import tdx_industry
        info = hotspots.get(code6) if isinstance(hotspots, dict) else None
        if isinstance(info, dict) and info.get('topic'):
            return str(info['topic'])
        tdx = tdx_industry(code6)
        if tdx and tdx[0]:
            return str(tdx[0])
        if code6 not in _batch:
            _batch[code6] = ''  # 防重入
            _batch.update(_fetch_ulist(list(_batch.keys()) + [code6] if False else [code6]))
        return _batch.get(code6) or ''

    return _resolve


def _build_sectors(pool: list, sec_of) -> List[Dict[str, Any]]:
    """涨停股按题材/行业聚合 + 梯队打分（归类的键由调用方提供）。"""
    by_sector: Dict[str, List[Dict[str, Any]]] = {}
    for it in pool:
        sec = sec_of(it.get('code6', '')) or '未分类'
        by_sector.setdefault(sec, []).append(it)
    sectors = []
    for sec, stocks in by_sector.items():
        if not sec or sec == '':
            continue
        zt_cnt = len(stocks)
        max_lb = max(int(s.get('lb', 1)) for s in stocks)
        has_multi = any(int(s.get('lb', 1)) >= 2 for s in stocks)
        has_first = any(int(s.get('lb', 1)) == 1 for s in stocks)
        complete = 2 if (has_multi and has_first) else 0
        score = zt_cnt + max_lb * 2 + complete
        active = zt_cnt >= _MIN_ZT or (max_lb >= 2 and zt_cnt >= _MIN_ZT_WEAK)
        sectors.append({
            'sector': sec, 'zt_count': zt_count_safe(zt_cnt), 'max_lianban': max_lb,
            'complete': complete > 0, 'score': score, 'active': active,
            'stocks': sorted(stocks, key=lambda s: -int(s.get('lb', 1))),
        })
    sectors.sort(key=lambda s: (-s['score'], -s['zt_count']))
    return sectors


def zt_count_safe(n: int) -> int:
    return int(n)


def _batch_quotes(full_codes: List[str]) -> Dict[str, Dict[str, float]]:
    """腾讯批量行情：一次请求全部 code（逗号分隔，~60/批）。返回 {code6:{price,prev,high20?}}。"""
    import urllib.request
    out: Dict[str, Dict[str, float]] = {}
    syms = []
    for c in full_codes:
        pref = 'sh' if c[0] in ('5', '6', '9') else 'sz'
        sym = pref + c
        idx = len(syms) // 60
        while len(syms) <= idx:
            syms.append([])
        syms[idx].append(sym)
    for batch in syms:
        if not batch:
            continue
        try:
            req = urllib.request.Request(
                'http://qt.gtimg.cn/q=' + ','.join(batch),
                headers={'User-Agent': 'Mozilla/5.0'})
            raw = urllib.request.urlopen(req, timeout=6).read().decode('gbk', errors='replace')
            for seg in raw.split(';'):
                if '="' not in seg:
                    continue
                sym, body = seg.split('="', 1)
                sym = sym.strip().rsplit('_', 1)[-1]
                f = body.rstrip('";\n').split('~')
                if len(f) < 40:
                    continue
                try:
                    out[sym[2:]] = {'price': float(f[3]), 'prev': float(f[4]),
                                    'name': str(f[1] or ''),
                                    'pct': float(f[32]) if len(f) > 32 and f[32] else 0.0}
                except (ValueError, IndexError):
                    continue
        except Exception:
            continue
    return out


def _kline_form(code: str, kdf) -> Optional[Dict[str, Any]]:
    """埋伏形态判定（用已拉好的日K，不在此拉数）。"""
    try:
        close = kdf['close'].astype(float).tolist()
        low = kdf['low'].astype(float).tolist()
        high = kdf['high'].astype(float).tolist()
        if len(close) < 30:
            return None
        ma5 = float(np.mean(close[-6:-1]))  # 昨5均线（不含今，无前视）
        ma20 = float(np.mean(close[-21:-1]))
        hi20 = float(np.max(high[-20:]))
        lo5 = float(np.min(low[-5:-1]))
        cur = close[-1]
        pullback = (hi20 - cur) / hi20 * 100 if hi20 > 0 else 0
        form = ''
        if cur >= ma5 and pullback >= 3:
            form = '强势回调埋伏'      # 回撤≥3%但站回/未破5日线
        elif pullback >= 10:
            form = '低位未启动'        # 离20日高>10%
        if not form:
            return None
        return {'form': form, 'pullback_pct': round(pullback, 1),
                'dist_to_high': round((hi20 - cur) / cur * 100, 1),
                'above_ma5': cur >= ma5, 'above_ma20': cur >= ma20}
    except Exception:
        return None


def _build_candidates(active_sectors: List[Dict[str, Any]], hotspots: Dict[str, Any]) -> List[Dict[str, Any]]:
    """前排异动板块 ∩ hotspots 热票 → 批量行情 + K线形态。"""
    from src.services.sector_chan_service import stock_industry
    sec_names = {s['sector'] for s in active_sectors[:_TOP_SECTORS]}
    picks: List[str] = []
    for code, info in (hotspots or {}).items():
        if not isinstance(code, str) or len(code) != 6:
            continue
        if str((info or {}).get('topic') or '') in sec_names:
            picks.append(code)
    picks = list(dict.fromkeys(picks))[:_MAX_CAND]
    if not picks:
        return []
    quotes = _batch_quotes(picks)
    out: List[Dict[str, Any]] = []

    def _one(code: str):
        try:
            from data_provider.tencent_fetcher import TencentFetcher
            kdf = TencentFetcher().get_daily_data(code, days=120)
            return code, _kline_form(code, kdf)
        except Exception:
            return code, None

    with ThreadPoolExecutor(max_workers=12) as px:
        for code, form in px.map(_one, picks):
            q = quotes.get(code)
            if not form or not q:
                continue
            try:
                ind = stock_industry(code) or ''
            except Exception:
                ind = ''
            ind = ind or str((hotspots.get(code) or {}).get('topic') or '')
            out.append({
                'code': code, 'name': q.get('name') or str((hotspots.get(code) or {}).get('leader') or ''),
                'sector': ind, 'topic': str((hotspots.get(code) or {}).get('topic') or ''),
                'price': q['price'], 'pct': q.get('pct', 0.0),
                **form,
                'heat': float((hotspots.get(code) or {}).get('heat') or 0),
            })
    out.sort(key=lambda c: -c.get('heat', 0))
    return out


def _build() -> Dict[str, Any]:
    zt_date, pool = _zt_pool_today()
    hotspots = _flat_hotspots()
    resolve = _topic_or_industry_resolver(hotspots)
    sectors = _build_sectors(pool, resolve)
    active = [s for s in sectors if s['active']]
    cands = _build_candidates(active, hotspots) if active else []
    return {
        'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
        'zt_date': zt_date,
        'total_zt': len(pool),
        'sectors': sectors,
        'active_sectors': [s['sector'] for s in active],
        'candidates': cands,
    }


def build_sector_momentum(force: bool = False) -> Dict[str, Any]:
    """板块情绪雷达（当日缓存秒回；force=重拉涨停池+批量行情，仍秒级）。"""
    today = time.strftime('%Y-%m-%d')
    if not force:
        if _cache.get('date') == today and _cache.get('result'):
            return _cache['result']
        try:
            if os.path.exists(OUT_PATH):
                with open(OUT_PATH, encoding='utf-8') as f:
                    doc = json.load(f)
                if str(doc.get('ts', '')).startswith(today):
                    _cache['date'] = today
                    _cache['result'] = doc
                    return doc
        except (OSError, ValueError):
            pass
    with _lock:
        if not force and _cache.get('date') == today and _cache.get('result'):
            return _cache['result']
        result = _build()
        try:
            with open(OUT_PATH, 'w', encoding='utf-8') as f:
                json.dump(result, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
        _cache['date'] = today
        _cache['result'] = result
        return result