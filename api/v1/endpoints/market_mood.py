# -*- coding: utf-8 -*-
"""大盘情绪端点: 复盘统计 / 指数序列 / 汇总卡。"""
from fastapi import APIRouter, Query

from src.services import market_mood
from src.services import market_mood_intraday

router = APIRouter()


@router.get("/review-stats")
def review_stats(
    start: str = Query(None, description="开始日期 YYYY-MM-DD"),
    end: str = Query(None, description="结束日期 YYYY-MM-DD"),
    limit: int = Query(None, description="最近 N 日"),
):
    """复盘统计序列（升序）。"""
    return market_mood.get_review_stats(start=start, end=end, limit=limit)


@router.get("/index-changes")
def index_changes(
    start: str = Query(None),
    end: str = Query(None),
):
    """指数序列（上证/深成/创业板/中证1000/全A）。"""
    return market_mood.get_index_changes(start=start, end=end)


@router.get("/intraday")
def market_mood_intraday_endpoint(
    force: bool = Query(False, description="跳过 45s 缓存强制刷新"),
):
    """盘中实时情绪快照（涨跌家数/两市额 + 涨停池口径）。盘后返回最近收盘数据。"""
    return market_mood_intraday._fetch(cache_ttl=45.0, force=force)


@router.get("/summary")
def summary(phase: str = Query("oscillation", description="oscillation|bull|bear")):
    """最新一日汇总卡（温度按行情判定权重重算）。"""
    return market_mood.get_summary(phase=phase)
