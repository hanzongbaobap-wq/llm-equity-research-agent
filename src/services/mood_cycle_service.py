# -*- coding: utf-8 -*-
"""题材情绪周期服务(2026-12-26 宝哥令): 全本地零网络依赖。
1. get_cycle(): 全历史情绪分曲线(2019起, mood_hist_fast 自算) + 阶段判定 + 冰点段 + 规则验证结论
2. get_boards(): 880板块指数矩阵(当日/5日/20日涨幅, 相对上证, 量能状态, 阶段标签)
3. get_engine(): 发动机榜 = 最近冰点段以来 880 板块相对上证超额排行
"""
import os, time, json, sqlite3, threading
import numpy as np

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_PATH = os.path.join(_REPO, "data", "stock_analysis.db")
BOARD_DIR = r"C:\new_tdx64\vipdoc\sh\lday"
ZS_CFGS = [r"C:\new_tdx64\T0002\hq_cache\tdxzs.cfg", r"C:\new_tdx64\T0002\hq_cache\tdxzs3.cfg"]

_CACHE = {}
_LOCK = threading.RLock()  # RLock: get_engine 持锁调 get_cycle 会重入（普通 Lock 会死锁）
TTL = 600
_BAD_WORDS = ("昨日", "ST", "连板", "涨停", "跌停", "大盘", "B股", "次新", "含可", "打板", "曾经")  # 统计型指数非题材


def _board_names():
    names = {}
    for cfg in ZS_CFGS:
        try:
            with open(cfg, "r", encoding="gbk", errors="ignore") as f:
                for line in f:
                    parts = line.strip().split("|")
                    if len(parts) >= 2 and parts[1].startswith("880"):
                        names[parts[1]] = parts[0].strip()
        except Exception:
            continue
    return names


def _read_day_close(path):
    """读 .day -> (dates np int, close np float, vol np float)"""
    import struct
    data = open(path, "rb").read()
    n = len(data) // 32
    if n == 0:
        return None
    arr = np.frombuffer(data[: n * 32], dtype=np.dtype(
        [("d", "<u4"), ("o", "<u4"), ("h", "<u4"), ("l", "<u4"), ("c", "<u4"), ("amt", "<u4"), ("v", "<u4"), ("rsv", "<u4")]))
    d = np.cumsum(arr["d"].astype(np.int64))  # 不需要（日期直接读）
    return arr["d"].astype(np.int64), arr["c"] / 100.0, arr["v"].astype(float)


def _load_hist():
    con = sqlite3.connect(DB_PATH, timeout=30)
    rows = con.execute("SELECT date, limit_up, limit_dn, up, down, amount_wan, b3plus FROM mood_hist_fast ORDER BY date").fetchall()
    con.close()
    return rows


def _rolling_rank(x, w=250):
    n = len(x)
    out = np.zeros(n)
    for i in range(n):
        lo = max(0, i - w + 1)
        wdw = x[lo:i + 1]
        out[i] = 100.0 * float((wdw < x[i]).mean()) if len(wdw) >= 30 else 50.0
    return out


def _stage_of(s, decay=False):
    if s < 20:
        return "冰点"
    if s < 40:
        return "修复"
    if s < 60:
        return "发酵"
    if s < 80:
        return "高潮"
    return "过热" if not decay else "退潮"


def _compute():
    rows = _load_hist()
    dates = [r[0] for r in rows]
    lu = np.array([r[1] for r in rows], float)
    dn = np.array([r[2] for r in rows], float)
    up = np.array([r[3] for r in rows], float)
    down = np.array([r[4] for r in rows], float)
    amt = np.array([r[5] for r in rows], float)
    b3 = np.array([r[6] for r in rows], float)
    lu_ratio = lu / np.maximum(lu + dn, 1.0)
    up_ratio = up / np.maximum(up + down, 1.0)
    a = _rolling_rank(lu_ratio)
    b = _rolling_rank(b3)
    c = _rolling_rank(up_ratio)
    d = _rolling_rank(amt)
    score = 0.35 * a + 0.25 * b + 0.20 * c + 0.20 * d
    score = np.convolve(score, np.ones(3) / 3.0, mode="same")  # 3日平滑: 单日涨跌停家数噪声大, 周期阶段看趋势
    stages = []
    for i in range(len(dates)):
        s = score[i]
        st = _stage_of(s)
        if i >= 5 and score[i - 5] - s > 18 and s >= 30:
            st = "退潮"
        stages.append(st)
    # ice segments
    segs = []
    i = 0
    while i < len(dates):
        if score[i] < 20:
            j = i
            while j + 1 < len(dates) and score[j + 1] < 20:
                j += 1
            segs.append({"start": dates[i], "end": dates[j], "days": j - i + 1, "min": round(float(score[i:j + 1].min()), 1)})
            i = j + 1
        else:
            i += 1
    cur = len(dates) - 1
    hist = [{"d": dates[i], "s": round(float(score[i]), 1), "st": stages[i]} for i in range(len(dates))]
    return {
        "date": dates[cur],
        "score": round(float(score[cur]), 1),
        "stage": stages[cur],
        "score_5d_ago": round(float(score[max(0, cur - 5)]), 1),
        "components": {
            "lu_ratio": round(float(lu_ratio[cur]) * 100, 1),
            "lu": int(lu[cur]), "dn": int(dn[cur]),
            "b3plus": int(b3[cur]), "up_pct": round(float(up_ratio[cur]) * 100, 1),
            "amt_wan": round(float(amt[cur]), 0),
            "r_lu_ratio": round(float(a[cur]), 0), "r_b3": round(float(b[cur]), 0),
            "r_up": round(float(c[cur]), 0), "r_amt": round(float(d[cur]), 0),
        },
        "ice_segments": segs[-8:],
        "history": hist[-420:],  # 近 420 交易日 (~1.7年) 给曲线
    }


def get_cycle():
    with _LOCK:
        now = time.time()
        if "cycle" in _CACHE and now - _CACHE["cycle"][0] < TTL:
            return _CACHE["cycle"][1]
        data = _compute()
        _CACHE["cycle"] = (now, data)
        return data


def _scan_boards():
    """全部 880 板块指数最新指标：当日%/5日%/20日%/量能比/相对上证"""
    names = _board_names()
    sh_code = "sh000001"
    try:
        sd, sc, sv = _read_day_close(os.path.join(BOARD_DIR, sh_code + ".day"))
        sh_last = sd[-1]
        sh_c = {int(sd[i]): float(sc[i]) for i in range(len(sd))}
    except Exception:
        sh_c = {}
        sh_last = None
    out = []
    files = [f for f in os.listdir(BOARD_DIR) if f.startswith("sh880") and f.endswith(".day")]
    for f in files:
        code = f[2:8]
        nm = names.get(code, "")
        if not nm or any(w in nm for w in _BAD_WORDS):
            continue
        try:
            d, c, v = _read_day_close(os.path.join(BOARD_DIR, f))
            n = len(c)
            if n < 25 or c[-2] <= 0:
                continue
            chg = (c[-1] / c[-2] - 1) * 100
            chg5 = (c[-1] / c[-6] - 1) * 100 if n >= 7 else 0.0
            chg20 = (c[-1] / c[-21] - 1) * 100 if n >= 22 else 0.0
            v5 = float(v[-5:].mean()); v20 = float(v[-20:].mean())
            vr = v5 / v20 if v20 > 0 else 0.0
            dt = int(d[-1])
            # 上证同区间涨幅
            sh20 = None
            if sh_last is not None and n >= 22:
                ds = int(d[-21])
                if ds in sh_c and sh_last in sh_c and sh_c[ds] > 0:
                    sh20 = (sh_c[sh_last] / sh_c[ds] - 1) * 100
            rel20 = chg20 - sh20 if sh20 is not None else None
            out.append({
                "code": code, "name": nm, "date": str(dt),
                "chg": round(float(chg), 2), "chg5": round(float(chg5), 2),
                "chg20": round(float(chg20), 2), "rel20": round(float(rel20), 2) if rel20 is not None else None,
                "vol_ratio": round(float(vr), 2),
            })
        except Exception:
            continue
    return out


def get_boards():
    with _LOCK:
        now = time.time()
        if "boards" in _CACHE and now - _CACHE["boards"][0] < TTL:
            return _CACHE["boards"][1]
        boards = _scan_boards()
        boards.sort(key=lambda x: -(x.get("chg20") or -999))
        data = {
            "date": boards[0]["date"] if boards else None,
            "count": len(boards),
            "top": boards[:15],
            "bottom": boards[-8:],
            "all": boards,
        }
        _CACHE["boards"] = (now, data)
        return data


def _qt_names(codes):
    """腾讯行情直连批量补名称（fail-open: 失败回空, 前端显示 code）。"""
    out = {}
    try:
        import requests
        syms = [("sh" if c.startswith("6") else "sz") + c for c in codes]
        for i in range(0, len(syms), 80):
            batch = ",".join(syms[i:i + 80])
            r = requests.get("https://qt.gtimg.cn/q=" + batch, timeout=5)
            for part in r.text.split(";"):
                if "=" not in part or "~" not in part:
                    continue
                key = part.split("=")[0].strip().replace("v_", "")
                fields = part.split("=")[1].strip('"').split("~")
                if len(fields) > 1:
                    out[key[2:]] = fields[1]
    except Exception:
        pass
    return out


def _compute_leaders():
    """高度周期状态机切波 -> 每波辨识度龙头 + 个股资金记忆（当过波龙头次数）。"""
    con = sqlite3.connect(DB_PATH, timeout=30)
    rows = con.execute("SELECT date, code, streak FROM limit_detail WHERE raw_is_blast=0 AND date>='20190101' ORDER BY date").fetchall()
    con.close()
    if not rows:
        return {"waves": [], "leader_cnt": {}, "top_memory": [], "n_waves": 0}
    days = sorted(set(r[0] for r in rows))
    dpos = {d: i for i, d in enumerate(days)}
    h = np.zeros(len(days))
    by_day = {}
    for d, code, streak in rows:
        by_day.setdefault(d, []).append((code, int(streak)))
    for d, lst in by_day.items():
        h[dpos[d]] = max(s for _, s in lst)
    waves = []; in_w = False; ws = 0; pk = 0; pk_i = 0
    for i in range(len(days)):
        hh = h[i]
        if not in_w:
            if hh >= 4:
                in_w = True; ws = i; pk = hh; pk_i = i
        else:
            if hh > pk:
                pk = hh; pk_i = i
            if hh <= 3 or hh <= pk - 3:
                waves.append((ws, i - 1, pk, pk_i)); in_w = False
    if in_w:
        waves.append((ws, len(days) - 1, pk, pk_i))
    wave_leaders = []; leader_cnt = {}
    for ws_i, wj_i, pk, pk_i in waves:
        best = {}
        for di in range(ws_i, wj_i + 1):
            for code, streak in by_day.get(days[di], []):
                if streak > best.get(code, 0):
                    best[code] = streak
        if not best:
            continue
        mx = max(best.values())
        cands = sorted([cc for cc, s in best.items() if s == mx])
        leader = cands[0]
        wave_leaders.append({"start": days[ws_i], "end": days[wj_i], "peak": int(pk), "leader": leader, "streak": int(mx)})
        leader_cnt[leader] = leader_cnt.get(leader, 0) + 1
    top_mem = sorted(leader_cnt.items(), key=lambda x: -x[1])[:15]
    return {"waves": wave_leaders, "leader_cnt": leader_cnt, "top_memory": top_mem, "n_waves": len(wave_leaders)}


def get_action():
    """介入候选: 多因子评分 = 周期位置 x 个股地位 x 断板承接 x 新鲜度。
    分歧只是状态不是结论: 分歧发生在好位置(冰点/修复/发酵)+承接强+地位硬 才是介入点;
    低位一致=加速可打, 高位一致=勿追。买在分歧卖在一致的完整语义。"""
    with _LOCK:
        eng = get_engine()
        cyc = get_cycle()
        anchor = eng["anchor"]
        a8 = anchor.replace("-", "") if anchor else "20260101"
        last_day = cyc["date"]
        stage = cyc["stage"]
        hdates = [h["d"] for h in cyc["history"]]
        hpos = {d: i for i, d in enumerate(hdates)}
        con = sqlite3.connect(DB_PATH, timeout=30)
        rows = con.execute(
            "SELECT code, COUNT(*) c, MAX(streak) mx, MAX(date) last, MIN(date) first FROM limit_detail "
            "WHERE date>=? AND raw_is_blast=0 GROUP BY code HAVING c>=2 "
            "ORDER BY mx DESC, c DESC, last DESC LIMIT 80", (a8,)).fetchall()
        all_rows = con.execute(
            "SELECT code, date, next_ret, is_blast FROM limit_detail WHERE date>=?", (a8,)).fetchall()
        con.close()
        last_nr = {}
        blast_dates = set()
        for c0, d0, n0, b0 in all_rows:
            if int(b0 or 0) == 1:
                blast_dates.add((c0, d0))
            else:
                last_nr.setdefault(c0, {})[d0] = n0
        ld = _compute_leaders()
        names = _qt_names(sorted(set([r[0] for r in rows] + [w["leader"] for w in ld["waves"][-12:]]
                          + [c for c, _ in ld["top_memory"]])))
        hi_mx = max((r[2] for r in rows), default=0)
        top_cnt = max((r[1] for r in rows), default=0)
        pos_score = {"冰点": 30, "修复": 30, "发酵": 22, "高潮": 10, "过热": 8, "退潮": 3}.get(stage, 15)
        # 地位: 用当前周期的梯队/先手标记(与周期树同口径); 不在本周期梯队里的按活跃次数归中军/梯队
        try:
            _h = get_history()
            _lad = _h["cycles"][-1]["ladder"] if _h.get("cycles") else {}
        except Exception:
            _lad = {}
        role_map = {}
        for _grp, _rn in (("leader", "高度龙"), ("lieutenants", "中军"), ("troops", "梯队")):
            for _p in _lad.get(_grp, []):
                role_map[_p["code"]] = "先手龙" if _p.get("pioneer") else _rn
        actives = []
        for code, cnt, mx, last, first in rows:
            gi = hpos.get(last)
            gap = (len(hdates) - 1 - gi) if gi is not None else 99
            brk_ret = last_nr.get(code, {}).get(last)
            brk_ret = round(float(brk_ret), 2) if brk_ret is not None else None
            next_d = hdates[gi + 1] if (gi is not None and gi + 1 < len(hdates)) else None
            next_blast = (code, next_d) in blast_dates if next_d else False
            role = role_map.get(code)
            if role is None:
                role = "中军" if cnt >= max(4, int(top_cnt * 0.7)) else "梯队"
            s_pos = pos_score
            s_role = {"先手龙": 25, "高度龙": 22, "中军": 16, "梯队": 8}.get(role, 8)
            # 断板承接: 次日炸板=接力失败(高位龙=减仓); 大涨未封=冲高分歧; 温和=健康; 大跌=出货
            if gap == 0:
                s_brk = 20  # 今日仍涨停=一致强化
            elif next_blast:
                s_brk = 5   # 次日炸板=接力失败
            elif brk_ret is None:
                s_brk = 10
            elif brk_ret >= 4:
                s_brk = 10  # 大涨未封=冲高分歧
            elif brk_ret >= -4:
                s_brk = 20  # 温和整理=健康分歧
            else:
                s_brk = 3   # 补跌
            s_gap = {0: 16, 1: 20, 2: 20, 3: 13, 4: 8, 5: 5}.get(gap, 3 if gap < 99 else 0)
            score = round(s_pos + s_role + s_brk + s_gap)
            hot_stage = stage in ("高潮", "过热")
            if gap == 0:
                if hot_stage:
                    state = "高位一致·勿追"
                elif role in ("先手龙", "高度龙") and s_pos >= 22:
                    state = "一致·加速"
                else:
                    state = "一致·观察"
            elif 1 <= gap <= 3:
                if next_blast and role in ("先手龙", "高度龙"):
                    state = "炸板·减仓"
                elif next_blast:
                    state = "炸板·分歧"
                elif brk_ret is not None and brk_ret >= 4:
                    state = "冲高未封·警惕"
                elif brk_ret is not None and brk_ret <= -4:
                    state = "断板补跌·规避"
                elif hot_stage:
                    state = "高位分歧·慎入"
                elif s_role >= 22 and s_brk >= 20 and s_pos >= 22:
                    state = "分歧·可介入"
                else:
                    state = "分歧·观察"
            else:
                state = "退潮·规避"
            actives.append({"code": code, "name": names.get(code, code), "lu_cnt": cnt,
                            "max_streak": mx, "last": last, "gap_days": gap, "state": state,
                            "score": score, "brk_ret": brk_ret, "role": role, "next_blast": next_blast,
                            "leader_cnt": ld["leader_cnt"].get(code, 0)})
        actives.sort(key=lambda x: -x["score"])
        return {
            "anchor": anchor, "stage": stage, "score": cyc["score"], "date": cyc["date"],
            "engine_top": eng["rank"][:10],
            "n_actives": len(actives),
            "actives": actives,
            "sh_base": eng["sh_base"],
            "n_waves": ld["n_waves"],
            "wave_leaders": [{"start": w["start"], "end": w["end"], "peak": w["peak"], "leader": w["leader"], "name": names.get(w["leader"], w["leader"]), "streak": w["streak"]} for w in ld["waves"][-12:]],
            "memory_top": [{"code": c, "name": names.get(c, c), "cnt": k} for c, k in ld["top_memory"]],
        }


def get_engine():
    """发动机榜: 最近冰点段首日 -> 今日, 880板块相对上证超额排行"""
    with _LOCK:
        cyc = get_cycle()
        segs = cyc["ice_segments"]
        hist = cyc["history"]
        now_idx = len(hist) - 1
        min_idx = max(0, now_idx - 20)
        anchor_idx = min_idx
        if segs:
            a_date = segs[-1]["start"].replace("-", "")
            a_idx = next((i for i, hh in enumerate(hist) if hh["d"].replace("-", "") == a_date), min_idx)
            anchor_idx = min(a_idx, min_idx)  # 冰点段首日与20交易日前取较早者, 保证区间不短于20日
        anchor = hist[anchor_idx]["d"]
        a_int = int(anchor.replace("-", ""))
        names = _board_names()
        try:
            sd, sc, sv = _read_day_close(os.path.join(BOARD_DIR, "sh000001.day"))
            sh_map = {int(sd[i]): float(sc[i]) for i in range(len(sd))}
        except Exception:
            sh_map = {}
        res = []
        series = {}
        sh_base = None
        for f in [x for x in os.listdir(BOARD_DIR) if x.startswith("sh880") and x.endswith(".day")]:
            code = f[2:8]
            nm = names.get(code, "")
            if not nm or any(w in nm for w in _BAD_WORDS):
                continue
            try:
                d, c, v = _read_day_close(os.path.join(BOARD_DIR, f))
                n = len(c)
                if n < 5:
                    continue
                if a_int is not None:
                    idx = int(np.searchsorted(d, a_int))
                    if idx >= n - 1:
                        continue
                    base = float(c[idx]); base_d = int(d[idx])
                else:
                    base = float(c[-21]) if n >= 22 else float(c[0]); base_d = int(d[-21]) if n >= 22 else int(d[0])
                cur = float(c[-1])
                gain = (cur / base - 1) * 100
                shb = None
                if sh_map and base_d in sh_map and int(d[-1]) in sh_map:
                    shb = sh_map
                res.append({"code": code, "name": nm,
                            "gain": round(gain, 2), "base_date": str(base_d)})
                series[code] = (d, c)
            except Exception:
                continue
        # 上证基准
        try:
            if a_int is not None:
                si = int(np.searchsorted(sd, a_int))
                if si < len(sc) - 1:
                    sh_base = {"from": str(int(sd[si])), "gain": round((float(sc[-1]) / float(sc[si]) - 1) * 100, 2)}
        except Exception:
            pass
        # 发动机板块 -> 关联活跃个股(个股涨停日与板块强势日共振, top3)
        try:
            a_lu = int(anchor.replace("-", "")) if anchor else None
            con2 = sqlite3.connect(DB_PATH, timeout=30)
            act_rows = con2.execute(
                "SELECT code, COUNT(*) c, MAX(streak) mx, MAX(date) last FROM limit_detail "
                "WHERE date>=? AND raw_is_blast=0 GROUP BY code HAVING c>=2 "
                "ORDER BY mx DESC, c DESC LIMIT 60", (a_lu,)).fetchall()
            codes_a = [r0[0] for r0 in act_rows]
            lu_days = {}
            if codes_a:
                ph = ",".join("?" * len(codes_a))
                for c0, d0 in con2.execute(
                        "SELECT code, date FROM limit_detail WHERE date>=? AND raw_is_blast=0 "
                        "AND code IN (%s) ORDER BY date" % ph, [a_lu] + codes_a).fetchall():
                    lu_days.setdefault(c0, set()).add(d0)
            con2.close()
            need2 = sorted(x for x in codes_a if x not in _NAME_CACHE)
            if need2:
                _NAME_CACHE.update(_qt_names(need2))
            for r0 in res:
                bs = series.get(r0["code"])
                stocks_r = []
                if bs:
                    bd, bc = bs
                    chg = {}
                    for i in range(1, len(bd)):
                        if bc[i - 1] > 0:
                            chg[int(bd[i])] = (float(bc[i]) / float(bc[i - 1]) - 1) * 100
                    scored = []
                    for c0, dset in lu_days.items():
                        ssum = sum(chg.get(int(x), 0.0) for x in dset)
                        if ssum > 0:
                            scored.append((c0, ssum))
                    scored.sort(key=lambda x: -x[1])
                    for c0, ssum in scored[:3]:
                        m0 = next((r_ for r_ in act_rows if r_[0] == c0), None)
                        if m0:
                            stocks_r.append({"code": c0, "name": _NAME_CACHE.get(c0, c0),
                                             "max_streak": int(m0[2]), "lu_cnt": int(m0[1]),
                                             "last": m0[3], "link": round(ssum, 1)})
                r0["stocks"] = stocks_r
        except Exception:
            pass
        res.sort(key=lambda x: -x["gain"])
        out = {"anchor": anchor, "sh_base": sh_base,
               "rank": res[:15], "today": cyc["date"], "score": cyc["score"], "stage": cyc["stage"]}
        # fill relative
        if sh_base:
            for r in out["rank"]:
                r["excess"] = round(r["gain"] - sh_base["gain"], 2)
        return out


def _score_series():
    """全历史(2019起)情绪分/阶段序列(与 get_cycle 同口径, 不截断)。"""
    rows = _load_hist()
    dates = [r[0] for r in rows]
    lu = np.array([r[1] for r in rows], float)
    dn = np.array([r[2] for r in rows], float)
    up = np.array([r[3] for r in rows], float)
    down = np.array([r[4] for r in rows], float)
    amt = np.array([r[5] for r in rows], float)
    b3 = np.array([r[6] for r in rows], float)
    lu_ratio = lu / np.maximum(lu + dn, 1.0)
    up_ratio = up / np.maximum(up + down, 1.0)
    a = _rolling_rank(lu_ratio)
    b = _rolling_rank(b3)
    c = _rolling_rank(up_ratio)
    d = _rolling_rank(amt)
    score = 0.35 * a + 0.25 * b + 0.20 * c + 0.20 * d
    score = np.convolve(score, np.ones(3) / 3.0, mode="same")
    stages = []
    for i in range(len(dates)):
        s = score[i]
        st = _stage_of(s)
        if i >= 5 and score[i - 5] - s > 18 and s >= 30:
            st = "退潮"
        stages.append(st)
    return dates, lu, dn, score, stages


def _board_series_all():
    """一次性读全部 880 板块指数日线: {code: (name, dates int64 np, close np)}。"""
    if "bs_all" in _CACHE and time.time() - _CACHE["bs_all"][0] < 3600:
        return _CACHE["bs_all"][1]
    names = _board_names()
    out = {}
    for f in [x for x in os.listdir(BOARD_DIR) if x.startswith("sh880") and x.endswith(".day")]:
        code = f[2:8]
        nm = names.get(code, "")
        if not nm or any(w in nm for w in _BAD_WORDS):
            continue
        try:
            d, c, v = _read_day_close(os.path.join(BOARD_DIR, f))
            if len(c) >= 10:
                out[code] = (nm, d, c)
        except Exception:
            continue
    _CACHE["bs_all"] = (time.time(), out)
    return out


_NAME_CACHE = {}


def get_history():
    """七年情绪周期全史(2019起): 每个冰点段开启一个周期, 逐周期给出
    阶段时间节点(兴旺衰败)/情绪分极值/高度(最高连板)/龙头波/主线板块/梯队结构(诞生-死亡)。"""
    with _LOCK:
        now = time.time()
        if "history" in _CACHE and now - _CACHE["history"][0] < 3600:
            return _CACHE["history"][1]
        dates, lu, dn, score, stages = _score_series()
        n = len(dates)
        # 周期切分: 情绪分 ZigZag 摆动(显著度>=25 分), 谷->峰->谷 = 一个完整情绪周期
        P = 25
        piv = []
        for i0 in range(3, n - 3):
            w = score[i0 - 3:i0 + 4]
            if score[i0] == w.max() and score[i0] > w.min():
                piv.append(("H", i0, float(score[i0])))
            elif score[i0] == w.min() and score[i0] < w.max():
                piv.append(("L", i0, float(score[i0])))
        zz = []
        for p in piv:
            kind, i0, v = p
            if not zz:
                zz.append(p)
                continue
            last = zz[-1]
            if kind == last[0]:
                if (kind == "H" and v >= last[2]) or (kind == "L" and v <= last[2]):
                    zz[-1] = p
            elif abs(v - last[2]) >= P:
                zz.append(p)
        lows = [p[1] for p in zz if p[0] == "L"]
        dpos = {d: i for i, d in enumerate(dates)}
        ld = _compute_leaders()
        ld_waves = ld["waves"]  # 全部波: {start,end,peak,leader,streak}(日期串)
        bseries = _board_series_all()
        try:
            sd, sc, sv = _read_day_close(os.path.join(BOARD_DIR, "sh000001.day"))
            sh_map = {int(sd[i]): float(sc[i]) for i in range(len(sd))}
        except Exception:
            sh_map = {}
        con = sqlite3.connect(DB_PATH, timeout=30)

        def _first_cmp(lo, hi, thr, want_ge):
            for i in range(lo, hi):
                if (score[i] >= thr) if want_ge else (score[i] <= thr):
                    return i
            return None

        def _build_cycle(t_i, t_j, pk_i, ongoing):
            a_dt, b_dt = dates[t_i], dates[t_j]
            trough_v = float(score[t_i])
            peak_v = float(score[pk_i])
            a_int, b_int = int(a_dt), int(b_dt)
            # 兴旺衰败时间节点: 冰点->启动->发酵->高潮->顶->退潮->出清
            nodes = [{"label": "冰点", "date": a_dt, "score": round(trough_v, 1), "d": 0}]
            run_i = _first_cmp(t_i + 1, pk_i + 1, trough_v + 12, True)
            if run_i:
                nodes.append({"label": "启动", "date": dates[run_i], "score": round(float(score[run_i]), 1), "d": run_i - t_i})
                fer_i = _first_cmp(run_i + 1, pk_i + 1, 55, True)
                if fer_i:
                    nodes.append({"label": "发酵", "date": dates[fer_i], "score": round(float(score[fer_i]), 1), "d": fer_i - t_i})
            nodes.append({"label": "顶", "date": dates[pk_i], "score": round(peak_v, 1), "d": pk_i - t_i})
            if pk_i + 1 < t_j:
                ebb_i = _first_cmp(pk_i + 1, t_j, peak_v - 15, False)
                if ebb_i:
                    nodes.append({"label": "退潮", "date": dates[ebb_i], "score": round(float(score[ebb_i]), 1), "d": ebb_i - t_i})
            nodes.append({"label": "进行中" if ongoing else "新冰点", "date": b_dt, "score": round(float(score[t_j]), 1), "d": t_j - t_i})
            w_lu = lu[t_i:t_j + 1]
            w_dn = dn[t_i:t_j + 1]
            lu_i = t_i + int(np.argmax(w_lu))
            dn_i = t_i + int(np.argmax(w_dn))
            q = con.execute(
                "SELECT date, code, streak FROM limit_detail WHERE date BETWEEN ? AND ? "
                "AND raw_is_blast=0 ORDER BY date", (a_dt, b_dt)).fetchall()
            per = {}
            for d0, code, streak in q:
                st_ = int(streak)
                p = per.get(code)
                if p is None:
                    p = per[code] = {"code": code, "birth": d0, "last": d0, "mx": st_, "cnt": 0, "mx_date": d0}
                p["last"] = d0
                p["cnt"] += 1
                if st_ > p["mx"]:
                    p["mx"] = st_
                    p["mx_date"] = d0
            mx_all = max((p["mx"] for p in per.values()), default=0)
            height_date = None
            if per:
                best = max(per.values(), key=lambda x: (x["mx"], x["cnt"]))
                height_date = best["mx_date"]
            # 断板日 = 末板日的下一交易日（该日不再涨停）
            for p in per.values():
                li = dpos.get(p["last"])
                p["break_date"] = dates[li + 1] if (li is not None and li + 1 < n) else None
            # 梯队角色: 龙头=最高板, 中军=反复活跃(涨停次数)前3, 梯队=其余高度>=3板前8
            pool = [p for p in per.values() if p["mx"] >= 2]
            pool.sort(key=lambda x: (-x["mx"], -x["cnt"], x["birth"]))
            leaders = [p for p in pool if p["mx"] == mx_all][:2]
            lead_codes = {p["code"] for p in leaders}
            rest = [p for p in pool if p["code"] not in lead_codes]
            lieuts = sorted([p for p in rest if p["mx"] >= 3], key=lambda x: (-x["cnt"], -x["mx"]))[:3]
            lt_codes = {p["code"] for p in lieuts}
            troops = [p for p in rest if p["code"] not in lt_codes][:8]
            for p in leaders + lieuts + troops:
                name_need.add(p["code"])
            # 先手龙(带动者): 周期内最早首板且高度≥3板——先于最高板龙启动的源头
            actives_hi = [p for p in per.values() if p["mx"] >= 3]
            first_birth = min((p["birth"] for p in actives_hi), default=None)
            early_top = None
            if first_birth:
                early = [p for p in actives_hi if p["birth"] == first_birth]
                early_top = max(early, key=lambda x: (x["mx"], x["cnt"]))
            for p in leaders + lieuts + troops:
                p["pioneer"] = bool(early_top and p["code"] == early_top["code"])
            waves = [w for w in ld_waves if w["end"] >= a_dt and w["start"] <= b_dt]
            for w in waves:
                name_need.add(w["leader"])
            boards_top = []
            if t_j - t_i >= 5:
                for code, (nm, bd, bc) in bseries.items():
                    i0 = int(np.searchsorted(bd, a_int))
                    i1 = int(np.searchsorted(bd, b_int))
                    if i1 >= len(bc):
                        i1 = len(bc) - 1
                    if i0 >= len(bc) - 1 or i1 - i0 < 6 or i0 >= i1:
                        continue
                    base = float(bc[i0])
                    if base <= 0:
                        continue
                    g = (float(bc[i1]) / base - 1) * 100
                    boards_top.append({"code": code, "name": nm, "gain": round(g, 1)})
            boards_top.sort(key=lambda x: -x["gain"])
            boards_top = boards_top[:5]
            shg = None
            s0v = sh_map.get(a_int)
            s1v = sh_map.get(b_int)
            if s0v and s1v:
                shg = round((s1v / s0v - 1) * 100, 1)
            if shg is not None:
                for bb in boards_top:
                    bb["excess"] = round(bb["gain"] - shg, 1)
            return {
                "idx": 0, "start": a_dt, "end": b_dt, "days": t_j - t_i + 1,
                "up_days": pk_i - t_i, "down_days": t_j - pk_i, "ongoing": ongoing,
                "trough": {"date": a_dt, "score": round(trough_v, 1)},
                "peak": {"date": dates[pk_i], "score": round(peak_v, 1)},
                "nodes": nodes,
                "lu_peak": {"date": dates[lu_i], "count": int(lu[lu_i])},
                "dn_peak": {"date": dates[dn_i], "count": int(dn[dn_i])},
                "n_lu": int(w_lu.sum()),
                "max_streak": int(mx_all), "max_streak_date": height_date,
                "waves": waves, "boards": boards_top,
                "ladder": {"leader": leaders, "lieutenants": lieuts, "troops": troops},
            }

        cycles = []
        name_need = set()
        for k in range(len(lows) - 1):
            t_i, t_j = lows[k], lows[k + 1]
            hp = [p for p in zz if p[0] == "H" and t_i < p[1] < t_j]
            pk_i = max(hp, key=lambda x: x[2])[1] if hp else t_i + int(np.argmax(score[t_i:t_j + 1]))
            c0 = _build_cycle(t_i, t_j, pk_i, False)
            c0["idx"] = len(cycles) + 1
            cycles.append(c0)
        last_l = lows[-1] if lows else 0
        if n - 1 > last_l:
            pk_i = last_l + int(np.argmax(score[last_l:]))
            c0 = _build_cycle(last_l, n - 1, pk_i, True)
            c0["idx"] = len(cycles) + 1
            cycles.append(c0)
        con.close()
        need = sorted(x for x in name_need if x not in _NAME_CACHE)
        if need:
            _NAME_CACHE.update(_qt_names(need))
        names = _NAME_CACHE
        for c0 in cycles:
            for grp in ("leader", "lieutenants", "troops"):
                for p in c0["ladder"][grp]:
                    p["name"] = names.get(p["code"], p["code"])
            for w in c0["waves"]:
                w["name"] = names.get(w["leader"], w["leader"])
        med = int(np.median([c0["days"] for c0 in cycles])) if cycles else 0
        out = {"from": dates[0], "to": dates[-1], "n_cycles": len(cycles), "median_days": med, "cycles": cycles}
        _CACHE["history"] = (time.time(), out)
        return out


def get_cycle_detail(idx):
    """单周期全景: 逐日情绪分 + 梯队股逐日生命轨迹(初升/加速/断板/反包/补跌) + 共振阵营(地位/互动)。"""
    with _LOCK:
        hist = get_history()
        cycles = hist["cycles"]
        if idx < 1 or idx > len(cycles):
            return {"error": "idx out of range", "idx": idx}
        c = cycles[idx - 1]
        a_dt, b_dt = c["start"], c["end"]
        codes, roles = [], {}
        for grp, rn in (("leader", "龙头"), ("lieutenants", "中军"), ("troops", "梯队")):
            for p in c["ladder"][grp]:
                if p["code"] not in roles:
                    codes.append(p["code"])
                    roles[p["code"]] = rn
        dates, lu, dn, score, stages = _score_series()
        i0 = next((i for i, d in enumerate(dates) if d == a_dt), 0)
        i1 = next((i for i, d in enumerate(dates) if d == b_dt), len(dates) - 1)
        day_dates = dates[i0:i1 + 1]
        day_idx = {d: k for k, d in enumerate(day_dates)}
        day_score = [round(float(score[i]), 1) for i in range(i0, i1 + 1)]
        con = sqlite3.connect(DB_PATH, timeout=30)
        day_lu = {}
        stocks = []
        for code in codes:
            q = con.execute("SELECT date, streak, is_blast, next_ret FROM limit_detail "
                            "WHERE code=? AND date BETWEEN ? AND ? ORDER BY date",
                            (code, a_dt, b_dt)).fetchall()
            daily = [0] * len(day_dates)
            blast = [0] * len(day_dates)
            next_rets = {}
            lu_days = []
            mx = 0
            for d0, streak, is_blast, nret in q:
                k = day_idx.get(d0)
                if k is None:
                    continue
                st_ = int(streak)
                daily[k] = st_
                if int(is_blast or 0) == 1 and st_ == 0:
                    blast[k] = 1
                if nret is not None:
                    next_rets[k] = round(float(nret), 2)
                if st_ >= 1:
                    lu_days.append(d0)
                    day_lu.setdefault(d0, set()).add(code)
                mx = max(mx, st_)
            stocks.append({"code": code, "name": code, "role": roles.get(code, "梯队"),
                           "daily": daily, "blast": blast, "next_rets": next_rets,
                           "lu_days": lu_days, "max_streak": mx})
        con.close()
        need = sorted(x for x in codes if x not in _NAME_CACHE)
        if need:
            _NAME_CACHE.update(_qt_names(need))
        for s in stocks:
            s["name"] = _NAME_CACHE.get(s["code"], s["code"])
        # 共振矩阵: 两两涨停日重叠>=2 天
        echo = []
        for i in range(len(stocks)):
            si = set(stocks[i]["lu_days"])
            for j in range(i + 1, len(stocks)):
                sj = set(stocks[j]["lu_days"])
                inter = sorted(set(si) & set(sj))
                if len(inter) >= 2:
                    echo.append({"a": stocks[i]["code"], "b": stocks[j]["code"],
                                 "days": len(inter), "dates": inter})
        # 阵营 = 共振连通分量; 分量内最高板 = 阵营龙头(事实上的板块地位)
        parent = {s["code"]: s["code"] for s in stocks}

        def _find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for e in echo:
            ra, rb = _find(e["a"]), _find(e["b"])
            if ra != rb:
                parent[rb] = ra
        camps = {}
        for s in stocks:
            camps.setdefault(_find(s["code"]), []).append(s)
        for root, members in camps.items():
            top = max(members, key=lambda x: (x["max_streak"], len(x["lu_days"])))
            for m in members:
                m["camp_leader"] = m["code"] == top["code"]
                m["camp_size"] = len(members)
        stocks.sort(key=lambda x: (x["role"] != "龙头", x["role"] != "中军", -x["max_streak"]))
        return {"idx": idx, "start": a_dt, "end": b_dt,
                "days": day_dates, "scores": day_score, "stocks": stocks, "echo": echo}


DETAILS_PATH = os.path.join(_REPO, "data", "mood_cycle_details.json")
NAMES_PATH = os.path.join(_REPO, "data", "mood_cycle_names.json")


def get_cycle_details_all():
    """全量周期详情: 磁盘持久化 + 增量现算(仅进行中周期), 前端一次拉齐后点选零请求。"""
    with _LOCK:
        now = time.time()
        if "details_all" in _CACHE and now - _CACHE["details_all"][0] < 300:
            return _CACHE["details_all"][1]
        hist = get_history()
        disk = {}
        try:
            if os.path.exists(DETAILS_PATH):
                with open(DETAILS_PATH, "r", encoding="utf-8") as f:
                    disk = json.load(f).get("cycles", {})
        except Exception:
            disk = {}
        try:
            if os.path.exists(NAMES_PATH):
                with open(NAMES_PATH, "r", encoding="utf-8") as f:
                    _NAME_CACHE.update(json.load(f))
        except Exception:
            pass
        out = {}
        last_i = len(hist["cycles"]) - 1
        for i, c in enumerate(hist["cycles"]):
            key = str(c["idx"])
            if key in disk and i != last_i:  # 历史周期直接用盘；进行中周期现算（数据会变）
                out[key] = disk[key]
                continue
            out[key] = get_cycle_detail(c["idx"])
        try:
            with open(DETAILS_PATH, "w", encoding="utf-8") as f:
                json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "cycles": out}, f, ensure_ascii=False)
            with open(NAMES_PATH, "w", encoding="utf-8") as f:
                json.dump(_NAME_CACHE, f, ensure_ascii=False)
        except Exception:
            pass
        res = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "n": len(out), "cycles": out}
        _CACHE["details_all"] = (now, res)
        return res