# -*- coding: utf-8 -*-
"""竞价接力候选池接口."""

from fastapi import APIRouter, HTTPException, Query

from src.services.auction_service import build_auction_pool

router = APIRouter()


@router.get("/pool")
async def auction_pool(refresh: bool = Query(False, description="强制重算（绕过当日缓存）")):
    """竞价接力候选池：情绪打分 + 候选股。同日内重复调用返回缓存。"""
    try:
        return build_auction_pool(force=refresh)
    except Exception as exc:  # noqa: BLE001 - 统一转 500
        raise HTTPException(status_code=500, detail=f"auction pool build failed: {exc}")


@router.get("/history")
async def auction_history(days: int = Query(30, ge=1, le=365, description="返回最近N个交易日")):
    """竞价候选池历史：每日最新一次构建的 pass 名单 + 全检查数。
    返回前先自动补记已收盘日的事后结果（幂等，append-only；失败不影响返回）。"""
    from fastapi.concurrency import run_in_threadpool

    from src.services.auction_history import load_history, settle_pending
    try:
        await run_in_threadpool(settle_pending, days=days)
    except Exception:  # noqa: BLE001 - 补记失败不阻塞历史返回
        pass
    return {'days': days, 'history': load_history(days=days)}
