# -*- coding: utf-8 -*-
"""缠论 Pine 复刻引擎（TradingView 缠论结构标注工具 Preview v0.4 的 Python 1:1 实现）。

对应源文件：workspace/缠论源码.pine（@version=6）
本引擎把 Pine 脚本的结构算法（K线合并→分型→笔→中枢→背驰→买卖点）逐条移植，
保证：DSA 用本引擎选出的股票，在 TradingView 上加载原脚本能看到同样的信号。

与 chan.py 的区别（Pine 是 Preview 简化版，勿与严格缠论混用）：
  - 笔力度 power = MACD 绝对柱面积累计差（ta.cum(|macd|)，不分红绿方向）
  - 中枢 = 3 连笔重叠（ZG=min三高 ZD=max三低），后续笔重叠则延伸
  - 背驰 = 相邻同向两笔比较（新笔创极值+更弱=趋势背驰；三笔重叠+更弱=盘整背驰）
  - 买卖点 = Preview 简化规则（一买/二买/三买 及其对称卖点）
  - 线段 = Preview 转折连接（非严格特征序列）

对外接口（纯函数，输入 DataFrame 输出信号列表）：
    analyze(df) -> dict{merged_count, pens, centers, buys, sells, divergences}

数据要求：df 包含 date/open/close/high/low 列，按时间升序。
"""
from __future__ import annotations

import os

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

# ==================== Pine 常量（与脚本 Inputs 对齐） ====================
MIN_RAW_BETWEEN = 4          # 笔端点之间最少原始K线（2026-09-25 宝哥拍板 5→4：保住高白快摆动三买+期望+50%，与TV设置同步改4保持对齐）
MAX_CENTERS_VIS = 45         # 中枢绘制建议上限（引擎全量识别，绘制层取最近 45 个）
MAX_BUYSELL_CENTERS = 12     # 买卖点只评估最近 12 个中枢
CONFIRMED_BARS_ONLY = True   # 仅用收盘K线更新结构（脚本默认开启）


@dataclass
class MergeBar:
    h: float
    l: float
    firstX: int
    lastX: int
    centerX: int
    mergeDir: int = 0  # 0 未定 / 1 上 / -1 下


@dataclass
class Fractal:
    kind: int          # 1 顶 / -1 底
    price: float
    x: int             # 原始K线序号（centerX）
    mergeIndex: int
    powerCum: float


@dataclass
class Pen:
    dir: int           # 1 上 / -1 下
    x1: int
    y1: float
    x2: int
    y2: float
    power: float


@dataclass
class Center:
    leftX: int
    rightX: int
    zg: float
    zd: float


@dataclass
class Signal:
    kind: str          # 一买/一卖/二买/二卖/三买/三卖/顶背离/底背离/顶盘背/底盘背
    x: int             # 原始K线序号
    price: float
    power: float = 0.0
    extra: str = ""


class ChanPineEngine:
    """Pine 缠论引擎。对每根 bar 顺序处理，结构与脚本一致。"""

    def __init__(self, min_raw_between: int = MIN_RAW_BETWEEN):
        self.min_raw_between = min_raw_between
        self.merged: List[MergeBar] = []
        self.fractals: List[Fractal] = []
        self.pens: List[Pen] = []
        self._inclusion_direction = 0
        self._last_evaluated_middle = -1
        self.macd_abs_cum: List[float] = []   # ta.cum(|macdHist|) 逐bar快照

    # ---------- MACD（与 Pine ta.ema 一致：ewm adjust=False 自起点累积） ----------
    @staticmethod
    def _calc_macd(df: pd.DataFrame) -> pd.Series:
        close = df["close"].astype(float)
        diff = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
        dea = diff.ewm(span=9, adjust=False).mean()
        return (diff - dea) * 2.0

    # ---------- 包含合并 ----------
    @staticmethod
    def _is_included(h1, l1, h2, l2) -> bool:
        return (h1 >= h2 and l1 <= l2) or (h2 >= h1 and l2 <= l1)

    def _direction_before_last(self) -> int:
        n = len(self.merged)
        if n >= 2:
            a, b = self.merged[n - 2], self.merged[n - 1]
            if b.h > a.h and b.l > a.l:
                return 1
            if b.h < a.h and b.l < a.l:
                return -1
        return 1 if self._inclusion_direction == 0 else self._inclusion_direction

    def _add_merged(self, bar_idx: int, high: float, low: float) -> None:
        if not self.merged:
            self.merged.append(MergeBar(high, low, bar_idx, bar_idx, bar_idx, 0))
            return
        last = self.merged[-1]
        if self._is_included(last.h, last.l, high, low):
            dir_ = last.mergeDir if last.mergeDir != 0 else self._direction_before_last()
            mh = max(last.h, high) if dir_ == 1 else min(last.h, high)
            ml = max(last.l, low) if dir_ == 1 else min(last.l, low)
            # 2026-09-10 修复: Pine 的 mergedCenter = mergedHigh != lastM.h or mergedLow != lastM.l
            # ? bar_index : lastM.centerX —— 只有高低点被"更新"（新的值成为新极值）才用当前bar，
            # 否则沿用旧 centerX。之前写反了（写成 mh != last.h，实际在新包扎吞并时几乎总是true）。
            # 但注意: 包含合并时新bar只是被"吸收"，若它没有刷新极值，centerX 不应变化。
            center = bar_idx if (mh != last.h or ml != last.l) else last.centerX
            # 上面对了——但真正的问题是：向下合并时 min() 几乎总是变小（吸收新bar），
            # 此时 center 应该是"产生新极值的那一根"。
            # Pine 里 center 只是调试字段，分型价格取 middleM.h/l，x 取 middleM.centerX。
            # 关键：h/l 来自哪根原始K线，x 就应该是哪根 —— 向下合并且低点刷新时，新 low 来自当前bar → center=bar_idx；
            # 若当前bar未刷新极值（被完全吞）→ center 不变。上面这行的确已表达此语义。
            self.merged[-1] = MergeBar(mh, ml, last.firstX, bar_idx, center, dir_)
            self._inclusion_direction = dir_
        else:
            new_dir = (1 if (high > last.h and low > last.l) else
                       -1 if (high < last.h and low < last.l) else self._inclusion_direction)
            self.merged.append(MergeBar(high, low, bar_idx, bar_idx, bar_idx, new_dir))
            self._inclusion_direction = new_dir
            self._evaluate_fractal()   # 追加新合并bar后评估新分型

    # ---------- 分型 ----------
    @staticmethod
    def _fractal_kind(a: MergeBar, b: MergeBar, c: MergeBar) -> int:
        is_top = b.h > a.h and b.h > c.h and b.l > a.l and b.l > c.l
        is_bot = b.l < a.l and b.l < c.l and b.h < a.h and b.h < c.h
        return 1 if is_top else -1 if is_bot else 0

    @staticmethod
    def _more_extreme(newer: Fractal, older: Fractal) -> bool:
        return newer.price >= older.price if newer.kind == 1 else newer.price <= older.price

    def _evaluate_fractal(self) -> None:
        """对应 Pine 的 appendedMergedBar + 倒数第二根合并bar评估。"""
        if len(self.merged) < 3:
            return
        middle_index = len(self.merged) - 2
        if middle_index <= self._last_evaluated_middle:
            return
        left, middle, right = self.merged[middle_index - 1], self.merged[middle_index], self.merged[middle_index + 1]
        kind = self._fractal_kind(left, middle, right)
        if kind != 0:
            # bar_index 是脚本全局序号；本地用合并bar对应的原始K线序号（lastX/centerX）
            fx_price = middle.h if kind == 1 else middle.l
            # powerCum: 取分型中心点所在原始bar位置的 macd_abs_cum 快照
            offset = max(0, middle.lastX - middle.centerX)
            cum_idx = middle.centerX
            fx_power = self.macd_abs_cum[cum_idx] if cum_idx < len(self.macd_abs_cum) else 0.0
            self._process_fractal(Fractal(kind, fx_price, middle.centerX, middle_index, fx_power))
        self._last_evaluated_middle = middle_index

    def _process_fractal(self, candidate: Fractal) -> None:
        n = len(self.fractals)
        if n == 0:
            self.fractals.append(candidate)
            return
        last = self.fractals[-1]
        if candidate.kind == last.kind:
            # Pine f_moreExtreme: 同型分型只有"更极端"才替换端点；
            # 2026-09-10 修复: 不更极端时必须直接忽略（不能落入反向分支新建端点）——
            # 五粮液周线 08-31 底 70.55 比 07-06 底 68.14 高，非极端，TV 忽略，
            # 我之前错误地继续往下走产生新端点 → 多画笔/多算中枢/假一买
            if self._more_extreme(candidate, last):
                self.fractals[-1] = candidate
                self._update_last_pen(candidate)
            # 不更极端 → 忽略（什么都不做）
        else:
            raw_between = abs(candidate.x - last.x) - 1
            price_valid = (candidate.price > last.price) if candidate.kind == 1 else (candidate.price < last.price)
            # 2026-09-10 00:32 确认：TV 与引擎的差异根因是"未收盘K线"——
            # 本周/当日/本根未走完时 TV（confirmedBarsOnly）不更新结构，
            # 引擎不应把半截K线当完整K线提前确认分型。
            # 解决：在 feed() 入口丢弃未收盘K线（见 feed 的 _drop_unclosed），此处恢复纯 Pine 逻辑。
            if raw_between >= self.min_raw_between and price_valid:
                self.fractals.append(candidate)
                self._create_pen(last, candidate)

    # ---------- 笔 ----------
    def _create_pen(self, a: Fractal, b: Fractal) -> None:
        dir_ = 1 if b.price > a.price else -1
        power = abs(b.powerCum - a.powerCum)
        self.pens.append(Pen(dir_, a.x, a.price, b.x, b.price, power))

    def _update_last_pen(self, endpoint: Fractal) -> None:
        if not self.pens:
            return
        p = self.pens[-1]
        p.x2, p.y2 = endpoint.x, endpoint.price
        p.dir = 1 if p.y2 > p.y1 else -1
        start = self.fractals[-2] if len(self.fractals) >= 2 else endpoint
        p.power = abs(endpoint.powerCum - start.powerCum)

    # ---------- 主流程 ----------
    @staticmethod
    def _drop_unclosed(df: pd.DataFrame, period: str) -> pd.DataFrame:
        """丢弃未收盘的最后一根K线（对齐 Pine confirmedBarsOnly=true）。

        日线：最后一根日期 == 今天（未走完）→ 剔除；
        周线：最后一根日期所在周 == 本周（未过完）→ 剔除；
        m30：最后一根时间属于当前未走完的 30 分钟段 → 剔除。
        """
        try:
            import datetime as _dt
            now = _dt.datetime.now()
            last_dt = pd.to_datetime(df["date"].iloc[-1])
            drop = False
            if period == "week":
                # 本周（周一为起点）未结束 → 最后一根周K未收盘
                week_start = (now - _dt.timedelta(days=now.weekday())).date()
                drop = last_dt.date() >= week_start
            elif period == "m30":
                # 当前 30 分钟段未结束（如 14:35 属于 14:30~15:00 段）
                seg_start = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
                drop = last_dt >= seg_start
            else:  # day
                # 2026-09-17 修复：盘中（15:00前）剔除当日K，盘后（15:00后）保留当日已收盘K。
                # 原逻辑 last_dt.date() >= now.date() 把盘后的当日K也剔掉，
                # 导致晚上/盘后扫描永远缺最后一根K → 底分型/三买判不出来（捷荣技术案例）。
                if last_dt.date() > now.date():
                    drop = True
                elif last_dt.date() == now.date():
                    # 同一日：15:00（A股收盘）前未收盘 → 剔除；之后已收盘 → 保留
                    drop = now < now.replace(hour=15, minute=0, second=0, microsecond=0)
                else:
                    drop = False  # 昨天及更早的K肯定已收盘
            if drop:
                return df.iloc[:-1].reset_index(drop=True)
        except Exception:  # noqa: BLE001 - 时间解析异常时保守不剔除
            pass
        return df

    def feed(self, df: pd.DataFrame, period: str = "day") -> None:
        # 2026-09-10: 对齐 Pine confirmedBarsOnly=true —— 先丢未收盘K线
        df = self._drop_unclosed(df, period)
        macd_hist = self._calc_macd(df)
        # 2026-09-09 修复: Pine 是 ta.cum(|macdHist|) = 先逐根 abs 再累计，
        # 之前写成 cumsum 后再 abs（正负抵消），导致 power 值全错、背驰/买卖点乱出
        self.macd_abs_cum = [float(v) for v in macd_hist.abs().cumsum()]
        self.df_dates = list(df["date"])
        highs = df["high"].astype(float).tolist()
        lows = df["low"].astype(float).tolist()
        for i in range(len(df)):
            self._add_merged(i, highs[i], lows[i])

    # ==================== 输出层（与脚本 barstate.islast 的绘制逻辑对齐） ====================
    def build_centers(self) -> List[Center]:
        """f_buildPreviewCenters：3连笔重叠成中枢 + 延伸。"""
        n = len(self.pens)
        centers: List[Center] = []
        if n < 3:
            return centers
        # 2026-11-25 宝哥令：中枢全量识别（原 made<45 上限在小级别图上会截掉最新中枢），绘制层自行取最近 N 个
        i = 0
        while i <= n - 3:
            a, b, c = self.pens[i], self.pens[i + 1], self.pens[i + 2]
            a_hi, a_lo = max(a.y1, a.y2), min(a.y1, a.y2)
            b_hi, b_lo = max(b.y1, b.y2), min(b.y1, b.y2)
            c_hi, c_lo = max(c.y1, c.y2), min(c.y1, c.y2)
            zg, zd = min(a_hi, b_hi, c_hi), max(a_lo, b_lo, c_lo)
            if zd <= zg:
                right_x = c.x2
                j = i + 3
                while j < n:
                    q = self.pens[j]
                    q_hi, q_lo = max(q.y1, q.y2), min(q.y1, q.y2)
                    if q_hi >= zd and q_lo <= zg:
                        right_x = q.x2
                        j += 1
                    else:
                        break
                centers.append(Center(a.x1, right_x, zg, zd))
                i = max(i + 1, j - 1)
            else:
                i += 1
        return centers

    def build_buy_sell(self, centers: List[Center]) -> List[Signal]:
        """f_buildPreviewCenters 内的买卖点逻辑：最近 MAX_BUYSELL_CENTERS 个中枢。"""
        signals: List[Signal] = []
        n = len(self.pens)
        if not centers or n < 3:
            return signals
        first = max(0, len(centers) - MAX_BUYSELL_CENTERS)
        seen: set = set()  # 去重
        # 2026-11-25 时序相邻中枢对重构（宝哥令，沪深300案例）：每支笔只对「rightX<=笔端点的
        # 时序最新中枢」评估——老中枢跨时间认领笔从结构上不可能（我武生物 8/20 一卖、沪深300
        # 跨年锚链同类问题一次性根治）。锚定与优先级语义不变。
        last_one_buy_low = None      # 最近一买低点：新一买必须跌破它（背了又背）
        one_buy_active = -1          # 最近一买笔索引（全局锚）
        anchor_open = False          # 一买回调尚未归属（二买待标）
        last_one_sell_high = None
        one_sell_active = -1
        sell_anchor_open = False
        cur_c = first - 1            # 时序相邻中枢指针（rightX<=笔端点的最新中枢）
        prev_cur_c = -999
        trend_dn = trend_up = False
        czg = czd = 0.0
        one_buy = one_sell = -1
        up_exited = down_exited = three_buy_made = three_sell_made = False
        for p_idx in range(2, n):
            p = self.pens[p_idx]
            while cur_c + 1 < len(centers) and centers[cur_c + 1].rightX <= p.x2:
                cur_c += 1
            if cur_c < first:
                continue  # 中枢窗口外（笔早于评估窗口）
            if cur_c != prev_cur_c:
                prev_cur_c = cur_c
                czg, czd = centers[cur_c].zg, centers[cur_c].zd
                trend_dn = cur_c > 0 and czg < centers[cur_c - 1].zd
                trend_up = cur_c > 0 and czd > centers[cur_c - 1].zg
                # 趋势结构切换 → 买侧参照重置（上涨中枢确认解锁，阳光电源案例）；
                # 卖侧参照不随下跌重置（修复③我武生物案例：降低高点反弹顶不得标一卖）
                if trend_up:
                    last_one_buy_low = None
                one_buy = one_sell = -1
                up_exited = down_exited = three_buy_made = three_sell_made = False
                if os.getenv("CHAN_DEBUG"):
                    print("[DBG中枢] c%d/%d zg=%.2f zd=%.2f trend_dn=%s trend_up=%s" % (cur_c, len(centers) - 1, czg, czd, trend_dn, trend_up))
            prev_same = self.pens[p_idx - 2]
            prev_pen = self.pens[p_idx - 1]
            if prev_pen.dir == 1 and prev_pen.y2 > czg:
                up_exited = True
            if prev_pen.dir == -1 and prev_pen.y2 < czd:
                down_exited = True
            # 一买=趋势背驰（i-2 对齐，与背离标签同参照——一买必然伴随底背离）
            if one_buy == -1 and trend_dn \
                    and p.dir == -1 and p.y2 < czd \
                    and p.y2 < prev_same.y2 - 1e-9 and p.power < prev_same.power \
                    and (last_one_buy_low is None or p.y2 < last_one_buy_low - 1e-9) \
                    and ("二买", p.x2) not in seen and ("三买", p.x2) not in seen \
                    and ("一买", p.x2) not in seen:
                signals.append(Signal("一买", p.x2, p.y2, p.power))
                seen.add(("一买", p.x2))
                one_buy = p_idx
                last_one_buy_low = p.y2
                one_buy_active = p_idx
                anchor_open = True
                if os.getenv("CHAN_DEBUG"):
                    print("[DBG一买] c%d czd=%.2f pen%d %s y2=%.2f last_low=%s" % (cur_c, czd, p_idx, str(self.df_dates[p.x2])[:10], p.y2, last_one_buy_low))
            # 一卖=趋势背驰（对称）
            if one_sell == -1 and trend_up \
                    and p.dir == 1 and p.y2 > czg \
                    and p.y2 > prev_same.y2 + 1e-9 and p.power < prev_same.power \
                    and (last_one_sell_high is None or p.y2 > last_one_sell_high + 1e-9) \
                    and ("二卖", p.x2) not in seen and ("三卖", p.x2) not in seen \
                    and ("一卖", p.x2) not in seen:
                signals.append(Signal("一卖", p.x2, p.y2, p.power))
                seen.add(("一卖", p.x2))
                one_sell = p_idx
                last_one_sell_high = p.y2
                one_sell_active = p_idx
                sell_anchor_open = True
                if os.getenv("CHAN_DEBUG"):
                    print("[DBG一卖] c%d czg=%.2f czd=%.2f pen%d %s y2=%.2f last_high=%s" % (cur_c, czg, czd, p_idx, str(self.df_dates[p.x2])[:10], p.y2, last_one_sell_high))
            # 二买：一买后第 2 支笔（首次回调）不破一买低 且 回抽已回中枢（y2<=czg）=二买（一次性）
            # 回抽不回中枢（y2>czg）=三买结构，由下方三买分支标注（2026-12-04 宝哥定口径：华东重机12/02案例）
            if anchor_open and one_buy_active >= 0 and p.dir == -1 and p_idx == one_buy_active + 2 \
                    and p.y2 <= czg \
                    and ("二买", p.x2) not in seen:
                if os.getenv("CHAN_DEBUG"):
                    print("[DBG二买评] c%d pen%d %s y2=%.2f L_B=%.2f" % (cur_c, p_idx, str(self.df_dates[p.x2])[:10], p.y2, self.pens[one_buy_active].y2))
                if p.y2 < self.pens[one_buy_active].y2 - 1e-9:
                    anchor_open = False  # 创新低：一买失效（背了又背），由新低一买接管
                else:
                    signals.append(Signal("二买", p.x2, p.y2, p.power))
                    seen.add(("二买", p.x2))
                    anchor_open = False  # 二买一次性
                    if os.getenv("CHAN_DEBUG"):
                        print("[DBG二买] c%d pen%d %s y2=%.2f" % (cur_c, p_idx, str(self.df_dates[p.x2])[:10], p.y2))
            # 二卖：一卖后第 2 支笔（首次反弹）不创一卖高=二卖（一次性）
            if sell_anchor_open and one_sell_active >= 0 and p.dir == 1 and p_idx == one_sell_active + 2 \
                    and ("二卖", p.x2) not in seen:
                if os.getenv("CHAN_DEBUG"):
                    print("[DBG二卖评] c%d pen%d %s y2=%.2f L_S=%.2f" % (cur_c, p_idx, str(self.df_dates[p.x2])[:10], p.y2, self.pens[one_sell_active].y2))
                if p.y2 > self.pens[one_sell_active].y2 + 1e-9:
                    sell_anchor_open = False  # 创新高：一卖失效（背了又背）
                    last_one_sell_high = p.y2  # 参照跟随结构新高（防降低高点标一卖）
                else:
                    signals.append(Signal("二卖", p.x2, p.y2, p.power))
                    seen.add(("二卖", p.x2))
                    sell_anchor_open = False  # 二卖一次性
                    if os.getenv("CHAN_DEBUG"):
                        print("[DBG二卖] c%d pen%d %s y2=%.2f" % (cur_c, p_idx, str(self.df_dates[p.x2])[:10], p.y2))
            if p.dir == 1 and p.y2 > czg:
                up_exited = True
            if p.dir == -1 and p.y2 < czd:
                down_exited = True
            # 三买：离开中枢后回踩不破上沿（同笔已有二买则不重复标）
            if up_exited and not three_buy_made and p.dir == -1 and p.y2 > czg \
                    and ("二买", p.x2) not in seen and ("三买", p.x2) not in seen:
                signals.append(Signal("三买", p.x2, p.y2, p.power))
                seen.add(("三买", p.x2))
                three_buy_made = True
                if one_buy_active >= 0 and p_idx > one_buy_active:
                    anchor_open = False  # 三买优先：一买回调已被三买标注
                last_one_buy_low = None  # 三买=上涨结构确认，一买新低参照重置
            # 三卖：离开中枢后反抽不回下沿
            if down_exited and not three_sell_made and p.dir == 1 and p.y2 < czd \
                    and ("二卖", p.x2) not in seen and ("三卖", p.x2) not in seen:
                signals.append(Signal("三卖", p.x2, p.y2, p.power))
                seen.add(("三卖", p.x2))
                three_sell_made = True
                if one_sell_active >= 0 and p_idx > one_sell_active:
                    sell_anchor_open = False  # 三卖优先：一卖回调已被三卖标注
                last_one_sell_high = None  # 三卖=下跌结构确认，一卖新高参照重置
        return signals

    def build_divergence(self) -> List[Signal]:
        """f_buildPreviewDivergence：相邻同向笔比较，趋势背驰 + 盘整背驰。"""
        signals: List[Signal] = []
        n = len(self.pens)
        if n < 3:
            return signals
        for i in range(2, n):
            old_p, mid_p, new_p = self.pens[i - 2], self.pens[i - 1], self.pens[i]
            if old_p.dir != new_p.dir:
                continue
            price_extreme = (new_p.y2 > old_p.y2) if new_p.dir == 1 else (new_p.y2 < old_p.y2)
            weaker = new_p.power < old_p.power
            overlap_low = max(min(old_p.y1, old_p.y2), max(min(mid_p.y1, mid_p.y2), min(new_p.y1, new_p.y2)))
            overlap_high = min(max(old_p.y1, old_p.y2), min(max(mid_p.y1, mid_p.y2), max(new_p.y1, new_p.y2)))
            has_center = overlap_low < overlap_high
            # 2026-11-25 三方对齐（缠师口径）：背驰必须围绕中枢——顶/底背离也要求三笔存在公共重叠
            if price_extreme and has_center and weaker:
                signals.append(Signal("顶背离" if new_p.dir == 1 else "底背离",
                                      new_p.x2, new_p.y2, new_p.power))
            elif (not price_extreme) and has_center and weaker:
                signals.append(Signal("顶盘背" if new_p.dir == 1 else "底盘背",
                                      new_p.x2, new_p.y2, new_p.power))
        return signals

    def build_segments(self) -> Dict[str, Any]:
        """【2026-11-25 三方对齐】对齐 Pine f_buildPreviewSegments：端点枢轴（比前后同向端点更极端）
        串联成转折线段 Preview；同向更极端替换端点，异向间隔 >=3 笔才收新端点。"""
        n = len(self.pens)
        if n == 0:
            return {"points": [], "candidate": None}

        def _ex(i: int) -> int:
            return self.pens[0].x1 if i == 0 else self.pens[i - 1].x2

        def _ey(i: int) -> float:
            return self.pens[0].y1 if i == 0 else self.pens[i - 1].y2

        def _ek(i: int) -> int:
            if i == 0:
                return -1 if self.pens[0].dir == 1 else 1
            return 1 if self.pens[i - 1].dir == 1 else -1

        sx: List[int] = []
        sy: List[float] = []
        sk: List[int] = []
        si: List[int] = []
        endpoint_count = n + 1
        for i in range(2, endpoint_count - 2):
            kind = _ek(i)
            y = _ey(i)
            prev_same = _ey(i - 2)
            next_same = _ey(i + 2)
            pivot = (y > prev_same and y > next_same) if kind == 1 else (y < prev_same and y < next_same)
            if not pivot:
                continue
            if not sk:
                sx.append(_ex(i)); sy.append(y); sk.append(kind); si.append(i)
            elif kind == sk[-1]:
                extreme = y >= sy[-1] if kind == 1 else y <= sy[-1]
                if extreme:
                    sx[-1] = _ex(i); sy[-1] = y; si[-1] = i
            elif i - si[-1] >= 3:
                sx.append(_ex(i)); sy.append(y); sk.append(kind); si.append(i)
        points = [{"x": sx[k], "y": sy[k], "kind": sk[k], "pen_index": si[k]} for k in range(len(sx))]
        candidate = {"x": _ex(n), "y": _ey(n), "kind": _ek(n)} if points else None
        return {"points": points, "candidate": candidate}

    def build_higher_centers(self, centers: List[Center]) -> List[Dict[str, Any]]:
        """【2026-11-25 三方对齐】对齐 Pine 高级中枢 Preview：相邻重叠中枢链合并为更高级区间（外包框）。"""
        out: List[Dict[str, Any]] = []
        z = 0
        while z <= len(centers) - 2:
            run_end = z + 1
            overlap_top = min(centers[z].zg, centers[run_end].zg)
            overlap_bottom = max(centers[z].zd, centers[run_end].zd)
            while run_end + 1 < len(centers) and overlap_bottom <= overlap_top:
                next_top = min(overlap_top, centers[run_end + 1].zg)
                next_bottom = max(overlap_bottom, centers[run_end + 1].zd)
                if next_bottom <= next_top:
                    run_end += 1
                    overlap_top = next_top
                    overlap_bottom = next_bottom
                else:
                    break
            if overlap_bottom <= overlap_top:
                group_top = centers[z].zg
                group_bottom = centers[z].zd
                for k in range(z + 1, run_end + 1):
                    group_top = max(group_top, centers[k].zg)
                    group_bottom = min(group_bottom, centers[k].zd)
                out.append({"x1": centers[z].leftX, "rightX": centers[run_end].rightX,
                            "zg": group_top, "zd": group_bottom})
                z = run_end + 1
            else:
                z += 1
        return out


def analyze(df: pd.DataFrame, min_raw_between: int = MIN_RAW_BETWEEN, period: str = "day") -> Dict[str, Any]:
    """一行入口：df(含 date/open/close/high/low，升序) → 完整结构+信号。

    period: day/week/m30 —— 用于丢弃未收盘的最后一根K线（对齐 Pine confirmedBarsOnly）。
    """
    engine = ChanPineEngine(min_raw_between=min_raw_between)
    engine.feed(df, period=period)
    centers = engine.build_centers()
    buys_sells = engine.build_buy_sell(centers)
    divergences = engine.build_divergence()
    # 2026-11-25 三方对齐：补齐与 TV 同构的线段与高级中枢数据层
    segments = engine.build_segments()
    higher_centers = engine.build_higher_centers(centers)
    return {
        "merged_count": len(engine.merged),
        "fractal_count": len(engine.fractals),
        "fractals": engine.fractals,   # 2026-09-11 新增：高白股策略需用分型序列（顶/底）
        "pen_count": len(engine.pens),
        "pens": engine.pens,
        "centers": centers,
        "signals": buys_sells + divergences,
        "segments": segments,
        "higher_centers": higher_centers,
        "_dates": [str(d) for d in engine.df_dates] if hasattr(engine, "df_dates") else [],
    }
