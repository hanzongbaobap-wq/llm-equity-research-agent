# -*- coding: utf-8 -*-
"""缠论 Pine 复刻·结构图画图（对应 TradingView 缠论结构标注 Preview v0.4 的视觉层）。

与 chanlun_plot.py（chan.py CPlotDriver）完全独立——本模块用 chan_pine_engine
算出的笔/中枢/背驰/买卖点，用 matplotlib 画出与 TradingView 脚本视觉一致的图：
  - K 线（阳红阴绿，与脚本 red-up-green-down 一致）
  - 笔：青色实线（最后一笔候选为虚线）— 脚本 upPenColor/downPenColor 均为 0x00BCD4
  - 线段（Preview）：黄色折线 — segmentColor 0xE1BE00
  - 中枢：黄色半透明框 + zg/zd 标注 — centerColor 0xE1BE00
  - 高级中枢：紫色半透明框 — higherCenterColor 0x7456AA
  - 买卖点：一买绿/二买青/三买蓝（label 上）；一卖红/二卖橙/三卖紫（label 下）
  - 背驰：黄色文字，顶背离上偏/底背离下偏
  - 力度数值：笔端点旁灰色数字

供 GET /api/v1/chanpine/{code}/plot 使用，也可命令行验证：
    python src/services/chan_pine_plot.py 601899 --period day
"""
from __future__ import annotations

import logging
import os
import re
import sys
import tempfile

import matplotlib
matplotlib.use("Agg")  # 无显示后端，必须在 pyplot 导入前

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from matplotlib import pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False

from src.services.chan_pine_engine import analyze  # noqa: E402

# 配色（与 Pine 脚本 Inputs 一致）
C_UP = "#00BCD4"        # 向上笔/所有笔色（脚本 up/down 同色）
C_CANDIDATE = "#5AC8FF"  # 候选笔（最右虚线）
C_SEG = "#E1BE00"       # 线段
C_CENTER = "#E1BE00"    # 中枢
C_HIGHER = "#7456AA"    # 高级中枢
BUY_COLORS = {"一买": "#00FF00", "二买": "#008080", "三买": "#0000FF"}
SELL_COLORS = {"一卖": "#FF0000", "二卖": "#FFA500", "三卖": "#800080"}
BUY_STYLE = {}  # placeholder


def _sig_color(sig, is_buy: bool) -> str:
    return BUY_COLORS.get(sig.kind, "#00FF00") if is_buy else SELL_COLORS.get(sig.kind, "#FF0000")


def render_chanpine_plot(code: str, days: int = 426, period: str = "day") -> bytes:
    """渲染单只股票的缠论 Pine 结构图，返回 PNG bytes。"""
    import pandas as pd
    from data_provider.tencent_fetcher import TencentFetcher

    fetcher = TencentFetcher()
    if period == "day":
        df = fetcher.get_daily_data(code, days=days)
    elif period == "week":
        df = fetcher.get_weekly_data(code, days=days)
    else:
        df = fetcher.get_minute_data(code, period=period, count=days)
    if df is None or df.empty or len(df) < 30:
        raise ValueError(f"{code}: {period} 数据不足（{0 if df is None else len(df)} 根）")

    result = analyze(df, period=period)  # 2026-09-10: 传入周期，剔除未收盘K线（对齐 TV confirmedBarsOnly）
    pens = result["pens"]
    centers = result["centers"]
    signals = result["signals"]

    closes = df["close"].astype(float).tolist()
    n = len(df)
    # x 坐标：K线索引（与 Pine bar_index 对应）
    x_idx = list(range(n))

    fig, ax = plt.subplots(figsize=(20, 10))

    # ---- K 线 ----
    w = 0.6
    for i in range(n):
        o, c, h, l = (float(df["open"].iloc[i]), float(df["close"].iloc[i]),
                      float(df["high"].iloc[i]), float(df["low"].iloc[i]))
        up = c >= o
        color = "#FF0000" if up else "#008000"  # 红涨绿跌（与脚本 rugd=True 一致）
        if up:
            ax.add_patch(Rectangle((i - w / 2, o), w, c - o, fill=False, color=color))
            ax.plot([i, i], [l, o], color)
            ax.plot([i, i], [c, h], color)
        else:
            ax.add_patch(Rectangle((i - w / 2, o), w, c - o, color=color))
            ax.plot([i, i], [l, h], color=color)

    # ---- 笔（青色实线；最后一笔候选虚线） ----
    for idx, p in enumerate(pens):
        is_last = idx == len(pens) - 1
        style = "--" if is_last else "-"
        color = C_CANDIDATE if is_last else C_UP
        ax.plot([p.x1, p.x2], [p.y1, p.y2], color=color, lw=2, ls=style, zorder=3)
        if is_last:
            ax.plot(p.x2, p.y2, "o", color=C_CANDIDATE, markersize=4, zorder=4)

    # ---- 线段（Preview，黄色） ----
    # 简化版：连接笔端点中隔点极值点（与 f_buildPreviewSegments 一致：端点 pivot）
    _seg_pts = []
    ep_count = len(pens) + 1
    if ep_count >= 5:
        def _ep(i):
            if i == 0:
                return pens[0].x1, pens[0].y1, (1 if pens[0].dir == 1 else -1)
            p = pens[i - 1]
            return p.x2, p.y2, (1 if p.dir == 1 else -1)
        sx, sy, sk = [], [], []
        _last_ep_idx = -5
        for i in range(2, ep_count - 3 + 1):
            kind = _ep(i)[2]
            y = _ep(i)[1]
            prev_same = _ep(i - 2)[1]
            next_same = _ep(i + 2)[1]
            pivot = (y > prev_same and y > next_same) if kind == 1 else (y < prev_same and y < next_same)
            if not pivot:
                continue
            if sk and sk[-1] == kind:
                extreme = (y >= sy[-1]) if kind == 1 else (y <= sy[-1])
                if extreme:
                    sx[-1], sy[-1] = _ep(i)[0], y
                    _last_ep_idx = i
            else:
                if not sk or (i - _last_ep_idx >= 3):
                    sx.append(_ep(i)[0]); sy.append(y); sk.append(kind)
                    _last_ep_idx = i
        for j in range(1, len(sx)):
            ax.plot([sx[j - 1], sx[j]], [sy[j - 1], sy[j]], color=C_SEG, lw=2, zorder=2)

    # ---- 中枢（黄色半透明框，含 zg/zd） ----
    for c in centers[-45:]:  # 2026-11-25 小级别中枢过多，只绘最近 45 个
        ax.add_patch(Rectangle((c.leftX, c.zd), c.rightX - c.leftX, c.zg - c.zd,
                               fill=True, facecolor=C_CENTER, alpha=0.15,
                               edgecolor=C_CENTER, lw=1, zorder=1))
        ax.text(c.rightX, c.zg, f"zg:{c.zg:.2f}", color=C_CENTER, fontsize=8,
                ha="right", va="bottom", zorder=5)
        ax.text(c.rightX, c.zd, f"zd:{c.zd:.2f}", color=C_CENTER, fontsize=8,
                ha="right", va="top", zorder=5)

    # ---- 买卖点标注（仅显示最近 12 个中枢范围内的，与脚本一致） ----
    for s in signals:
        if s.x < 0 or s.x >= n:
            continue
        is_buy = s.kind.endswith("买")
        color = _sig_color(s, is_buy)
        vy = "bottom" if is_buy else "top"
        dy = 0.02 * (closes[s.x] or 1)
        label_y = closes[s.x] - dy if is_buy else closes[s.x] + dy
        ax.annotate(s.kind, (s.x, closes[s.x]),
                    xytext=(s.x, label_y), ha="center", va=vy,
                    color=color, fontsize=11, fontweight="bold", zorder=6)

    # ---- 背驰标注（黄色，顶背离上偏/底背离下偏） ----
    for s in signals:
        if not s.kind.endswith(("背离", "盘背")):
            continue
        if s.x < 0 or s.x >= n:
            continue
        offset = 0.04 * (closes[s.x] or 1)
        is_top = s.kind in ("顶背离", "顶盘背")
        label_y = closes[s.x] + offset if is_top else closes[s.x] - offset
        ax.annotate(s.kind, (s.x, closes[s.x]),
                    xytext=(min(s.x + 2, n - 1), label_y), ha="left",
                    color=C_SEG, fontsize=10, zorder=6)

    # ---- 力度数值（灰色小字，最近 90 笔内） ----
    for idx, p in enumerate(pens):
        if idx < len(pens) - 90:
            continue
        signed = p.power if p.dir == 1 else -p.power
        ax.text(p.x2, p.y2, f"{signed:.3f}", color=C_SEG, fontsize=7, alpha=0.8,
                ha="center", va="bottom", zorder=5)

    # ---- 标题与坐标 ----
    ax.set_title(f"{code} 缠论Pine {period}（Preview v0.4 同源）", fontsize=16, loc="left", color="r")
    ax.set_xlim(-2, n + 2)
    ax.grid(True, alpha=0.3)
    # 日期刻度（稀疏）
    tick_step = max(1, n // 10)
    tick_idx = list(range(0, n, tick_step))
    ax.set_xticks(tick_idx)
    ax.set_xticklabels([str(df["date"].iloc[i])[:10] for i in tick_idx], rotation=45, fontsize=8)

    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix=f"chanpine_{code}_")
        os.close(fd)
        plt.savefig(tmp_path, bbox_inches="tight", dpi=110)
        with open(tmp_path, "rb") as fh:
            return fh.read()
    finally:
        plt.close(fig)
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:  # noqa: S110
                pass


if __name__ == "__main__":
    _period = "day"
    _codes = []
    for _a in sys.argv[1:]:
        if _a in ("day", "week", "m30"):
            _period = _a
        else:
            _codes.append(_a)
    for _c in _codes or ["601899"]:
        _c = re.sub(r"\D", "", _c)
        try:
            _png = render_chanpine_plot(_c, period=_period)
            _out = os.path.join(_PROJECT_ROOT, "chan_plot_debug", f"chanpine_{_c}_{_period}.png")
            os.makedirs(os.path.dirname(_out), exist_ok=True)
            with open(_out, "wb") as _fh:
                _fh.write(_png)
            print(f"OK {_c} {_period} -> {_out} ({len(_png)} bytes)")
        except Exception as _exc:  # noqa: BLE001
            print(f"FAIL {_c} {_period}: {_exc}")