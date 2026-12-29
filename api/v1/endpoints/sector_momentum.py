# -*- coding: utf-8 -*-
"""板块情绪跟踪接口（盘中异动雷达）."""

from fastapi import APIRouter, HTTPException, Query

from src.services.sector_momentum_service import build_sector_momentum

router = APIRouter()


@router.get("/pool")
async def sector_momentum(refresh: bool = Query(False, description="强制刷新（重拉涨停池+批量行情，秒级）")):
    """板块情绪雷达：异动板块梯队 + 埋伏候选。当日缓存秒回，force 秒级刷新。"""
    try:
        return build_sector_momentum(force=refresh)
    except Exception as exc:  # noqa: BLE001 - 统一转 500
        raise HTTPException(status_code=500, detail=f"sector momentum build failed: {exc}")