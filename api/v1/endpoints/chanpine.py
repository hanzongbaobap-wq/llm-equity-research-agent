# -*- coding: utf-8 -*-
"""缠论 Pine 复刻·API 路由（与 chanlun.py 平行，独立画图引擎）。

供选股页"缠论Pine"策略点击查看结构图：K线+笔+线段+中枢+买卖点+背驰，
视觉与 TradingView 缠论结构标注 Preview v0.4 一致。
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Query, Response

from src.services.chan_pine_plot import render_chanpine_plot

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "/{code}/plot",
    responses={
        200: {"content": {"image/png": {}}, "description": "缠论 Pine 结构图 PNG"},
        400: {"description": "股票代码格式错误"},
        404: {"description": "数据不足或获取失败"},
        500: {"description": "服务器错误"},
    },
    summary="获取股票缠论Pine结构图",
    description="用缠论Pine引擎（TradingView同源）绘制 K线+笔+线段+中枢+买卖点+背驰，返回 PNG。",
)
def get_chanpine_plot(
    code: str,
    days: int = Query(426, ge=30, le=800, description="K线根数"),
    period: str = Query("day", pattern="^(day|week|m30)$", description="周期: day=日线 / week=周线 / m30=30分钟"),
) -> Response:
    code6 = re.sub(r"\D", "", code.strip())
    if len(code6) != 6:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_stock_code", "message": "缠论Pine结构图仅支持 6 位 A 股代码"},
        )
    try:
        png_bytes = render_chanpine_plot(code6, days=days, period=period)
    except ValueError as exc:
        logger.warning("缠论Pine绘图失败（%s）: %s", code6, exc)
        raise HTTPException(
            status_code=404,
            detail={"error": "no_data", "message": str(exc)},
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("缠论Pine绘图异常（%s）: %s", code6, exc, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={"error": "internal_error", "message": "缠论Pine结构图生成失败"},
        )
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=300"},
    )