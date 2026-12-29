# -*- coding: utf-8 -*-
"""竞价接力候选池历史存档（2026-10-28 宝哥需求：带历史记录 + 补记）。

三层存储：
  1. 每日快照   chan_backtest/auction_pool_history/auction_pool_YYYY-MM-DD_HHMMSS.json
                （每次构建完整存档，含 candidates + all_checked）
  2. 追加明细   chan_backtest/auction_history.jsonl
                （一行一只候选/被检查股：选股当时的 gap/竞价占比/首封/连板/炸板/价格）
  3. 聚合查询   load_history(days)：按日期取每日最新一次构建的 pass 名单
build_type: 'live'=当日实时构建  'backfill'=事后补记
"""
from __future__ import annotations

import glob
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import requests

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
HIST_DIR = os.path.join(_PROJECT_ROOT, 'chan_backtest', 'auction_pool_history')
HIST_JSONL = os.path.join(_PROJECT_ROOT, 'chan_backtest', 'auction_history.jsonl')

ROW_KEYS = ('code', 'code6', 'name', 'gap', 'ratio_pct', 'amt_source', 'first_seal', 'early_seal',
            'lianban', 'breaks', 'open', 'zt_price', 'pass', 'note',
            # 补记的事后结果字段（live 行为 None，backfill 才有）
            'outcome_day_chg_pct', 'outcome_high_pct', 'outcome_close_zt', 'outcome_status', 'next_date',
            'outcome_next_open_pct', 'outcome_next_high_pct', 'outcome_next_close_pct', 'outcome_next_status')


def _ensure_dir() -> None:
    os.makedirs(HIST_DIR, exist_ok=True)


def save_snapshot(doc: Dict[str, Any], build_type: str = 'live') -> Optional[str]:
    """把一次构建结果落成每日快照 + 追加 JSONL 明细。永不向主流程抛异常。"""
    try:
        _ensure_dir()
        ts = str(doc.get('ts') or time.strftime('%Y-%m-%d %H:%M:%S'))
        date = ts[:10]
        snap = os.path.join(HIST_DIR, f'auction_pool_{date}_{ts[11:19].replace(":", "")}.json')
        with open(snap, 'w', encoding='utf-8') as f:
            json.dump(doc, f, ensure_ascii=False)
        rows: List[Dict[str, Any]] = []
        for row in (doc.get('all_checked') or []):
            if not isinstance(row, dict):
                continue
            r: Dict[str, Any] = {'date': date, 'ts': ts, 'build_type': build_type,
                                 'mood': doc.get('mood'), 'position': doc.get('position'),
                                 'zt_date': doc.get('zt_date'), 'amt_mode': doc.get('amt_mode')}
            for k in ROW_KEYS:
                r[k] = row.get(k)
            rows.append(r)
        if rows:
            with open(HIST_JSONL, 'a', encoding='utf-8') as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + '\n')
        return snap
    except Exception:
        return None


def load_history(days: int = 30) -> List[Dict[str, Any]]:
    """按日期聚合：每日取最新一次构建，返回 pass 名单 + 全检查数。单次扫描。"""
    if not os.path.exists(HIST_JSONL):
        return []
    latest_ts: Dict[str, str] = {}
    rows_by_date: Dict[str, List[Dict[str, Any]]] = {}
    with open(HIST_JSONL, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            dt = str(r.get('date') or '')
            ts = str(r.get('ts') or '')
            if not dt:
                continue
            if ts >= latest_ts.get(dt, ''):
                latest_ts[dt] = ts
            rows_by_date.setdefault(dt, []).append(r)
    out = []
    for dt in sorted(latest_ts, reverse=True)[:max(1, int(days))]:
        ts = latest_ts[dt]
        raw_rows = [r for r in rows_by_date.get(dt, []) if str(r.get('ts') or '') == ts]
        # append-only 存储会在重跑时产生同键重复行：读取时按 code 去重（保留最后一条），不删磁盘数据
        dedup = {}
        for r in raw_rows:
            dedup[str(r.get('code') or '')] = r
        rows = list(dedup.values())
        cands = [r for r in rows if r.get('pass')]
        cands.sort(key=lambda x: (-int(x.get('breaks') or 0), -(x.get('ratio_pct') or 0)))
        first = rows[0] if rows else {}
        out.append({'date': dt, 'ts': ts, 'build_type': first.get('build_type'),
                    'mood': first.get('mood'), 'position': first.get('position'),
                    'zt_date': first.get('zt_date'), 'amt_mode': first.get('amt_mode'),
                    'candidates': cands, 'checked_count': len(rows)})
    return out


def _limit_pct(code6: str) -> float:
    return 0.20 if str(code6)[:3] in ('300', '301') else 0.10


def _fetch_daily_ohlc(codes: List[str], n: int = 200) -> Dict[str, Dict[str, tuple]]:
    """腾讯日K（前复权），返回 {code: {date: (open, close, high, low)}}。窗口 200 交易日，
    不受分时 5 天滚动窗口限制——分时滑出后仍可补真实开/收盘（2026-10-30 宝哥需求）。"""
    out: Dict[str, Dict[str, tuple]] = {}

    def one(code: str) -> None:
        try:
            u = f'https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{n},qfq'
            d = requests.get(u, headers={'User-Agent': 'Mozilla/5.0'}, timeout=15).json()['data'][code]
            rows = d.get('qfqday') or d.get('day') or []
            m: Dict[str, tuple] = {}
            for r in rows:  # 项序 [日期, 开, 收, 高, 低, 量]
                m[str(r[0])] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if m:
                out[code] = m
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(one, set(codes)))
    return out


def settle_pending(days: int = 30) -> int:
    """补记历史候选的真实开/收盘（2026-10-30 宝哥：盘中可写盘中，过次日必须落真实数据）。

    判定：当日/次日已过收盘（次日 < 今天，或 = 今天且已过 15:00）→ 用日K真实 OHLC
    补齐 outcome_* 并标 closed；未收盘的保持原状（intraday/None）。
    append-only：复制原行、同 ts 追加，load_history 同批按 code 保留最后一条 → 自动覆盖，
    不删任何历史数据。只处理 pass=True 候选（省请求）；幂等；单只失败不影响整体。
    返回补记行数。"""
    if not os.path.exists(HIST_JSONL):
        return 0
    latest_ts: Dict[str, str] = {}
    rows_by_date: Dict[str, List[Dict[str, Any]]] = {}
    with open(HIST_JSONL, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            dt = str(r.get('date') or '')
            ts = str(r.get('ts') or '')
            if not dt:
                continue
            if ts >= latest_ts.get(dt, ''):
                latest_ts[dt] = ts
            rows_by_date.setdefault(dt, []).append(r)

    today = time.strftime('%Y-%m-%d')
    after_close = time.strftime('%H%M') >= '1500'
    todo: List[Dict[str, Any]] = []
    for dt in sorted(latest_ts, reverse=True)[:max(1, int(days))]:
        day_done = dt < today or (dt == today and after_close)
        if not day_done:
            continue  # 当日未收盘：整日保持盘中，不补
        ts = latest_ts[dt]
        batch = [r for r in rows_by_date.get(dt, []) if str(r.get('ts') or '') == ts]
        dedup: Dict[str, Dict[str, Any]] = {}
        for r in batch:
            dedup[str(r.get('code') or '')] = r
        for r in dedup.values():
            if not r.get('pass'):
                continue  # 被筛掉的行不补（省请求）
            if r.get('outcome_status') == 'closed' and r.get('outcome_next_status') == 'closed':
                continue  # 幂等：已落定
            todo.append(r)
    if not todo:
        return 0
    ohlc = _fetch_daily_ohlc([r.get('code') or '' for r in todo])
    new_rows: List[Dict[str, Any]] = []
    for r in todo:
        k = ohlc.get(r.get('code') or '')
        dt = str(r.get('date') or '')
        if not k or dt not in k:
            continue  # 当日无K线（停牌等），保持原状
        dates = sorted(k)
        o, c, h, _l = k[dt]
        prevs = [x for x in dates if x < dt]
        prev_close = k[prevs[-1]][1] if prevs else None
        if not prev_close:
            gap, op = r.get('gap'), r.get('open')
            prev_close = (op / (1 + gap / 100.0)) if (gap is not None and op) else None
        if not prev_close:
            continue
        r2 = dict(r)
        r2['outcome_day_chg_pct'] = round((c / prev_close - 1) * 100, 2)
        r2['outcome_high_pct'] = round((h / prev_close - 1) * 100, 2)
        ztp = r.get('zt_price') or round(prev_close * (1 + _limit_pct(r.get('code6') or '')), 2)
        r2['outcome_close_zt'] = bool(c >= ztp - 0.005)
        r2['outcome_status'] = 'closed'
        nxt = next((x for x in dates if x > dt), None)
        if nxt:
            no, nc, nh, _nl = k[nxt]
            r2['next_date'] = nxt
            r2['outcome_next_open_pct'] = round((no / c - 1) * 100, 2)
            nxt_done = nxt < today or (nxt == today and after_close)
            if nxt_done:
                r2['outcome_next_high_pct'] = round((nh / c - 1) * 100, 2)
                r2['outcome_next_close_pct'] = round((nc / c - 1) * 100, 2)
                r2['outcome_next_status'] = 'closed'
            else:
                r2['outcome_next_status'] = 'intraday'  # 次日盘中：开盘可落，收盘/最高等收盘后再补
        new_rows.append(r2)
    if new_rows:
        with open(HIST_JSONL, 'a', encoding='utf-8') as f:
            for r in new_rows:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')
    return len(new_rows)


def purge_old_snapshots(keep_days: int = 90) -> int:
    """快照文件超过 keep_days 天的清理（jsonl 明细保留）。"""
    if not os.path.isdir(HIST_DIR):
        return 0
    cutoff = time.time() - keep_days * 86400
    n = 0
    for f in glob.glob(os.path.join(HIST_DIR, '*.json')):
        try:
            if os.path.getmtime(f) < cutoff:
                os.remove(f)
                n += 1
        except OSError:
            pass
    return n
