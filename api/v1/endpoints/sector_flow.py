# -*- coding: utf-8 -*-
"""行业行情端点: 板块涨跌+主力资金流(实时快照, 60s缓存)。"""
from fastapi import APIRouter, HTTPException, Query

from src.services import sector_flow_service as svc

router = APIRouter()


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except RuntimeError as e:  # EM 拉取失败且无旧缓存
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/sectors")
def sectors(
    kind: str = Query("industry", description="industry|concept"),
    pct_min: float = Query(None), pct_max: float = Query(None),
    flow_min: float = Query(None, description="主力净流入下限(亿)"),
    flow_max: float = Query(None, description="主力净流入上限(亿)"),
    q: str = Query(None, description="板块名模糊"),
    limit: int = Query(100),
):
    """板块列表+统计+快速筛选。"""
    return _guard(svc.get_sectors, kind, pct_min=pct_min, pct_max=pct_max,
                  flow_min=flow_min, flow_max=flow_max, q=q, limit=limit)


@router.get("/sectors/flow-rank")
def flow_rank(kind: str = Query("industry"), n: int = Query(10)):
    """资金流向分布: 净流入/净流出 TOP n。"""
    return _guard(svc.get_flow_rank, kind, n)


@router.get("/sectors/history")
def sector_history(code: str = Query(...), days: int = Query(10)):
    """单板块历史主力资金流(日)。"""
    return svc.get_sector_history(code, days)
