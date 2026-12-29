# -*- coding: utf-8 -*-
"""LLM 板块全景看板端点: 主题热度 / 市场环境 / 关注池。"""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from src.services import llm_board

router = APIRouter()


class WatchReq(BaseModel):
    name: str
    code: str = ""
    action: str = "add"


@router.get("/themes")
def themes(
    top: int = Query(20, description="主题数量上限"),
    use_llm: bool = Query(True, description="是否生成 LLM 理由"),
    force: bool = Query(False, description="强制后台重建(手动刷新)"),
):
    """主题热度卡片(含新闻证据+LLM理由; 快照秒回+后台刷新)。"""
    try:
        return llm_board.get_themes(top=top, use_llm=use_llm, force=force)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/market-env")
def market_env(
    use_llm: bool = Query(True),
    force: bool = Query(False, description="强制后台重建(手动刷新)"),
):
    """市场环境: 规则判定+置信度+LLM叙事(快照秒回+每日自动+手动刷新)。"""
    return llm_board.get_market_env(use_llm=use_llm, force=force)


@router.get("/watchlist")
def watchlist():
    """关注/观察池(含自关注日累计涨跌)。"""
    return llm_board.watch_list()


@router.post("/watchlist")
def watchlist_mutate(req: WatchReq):
    """关注/取消关注主题。"""
    if req.action == "remove":
        return llm_board.watch_remove(req.name)
    return llm_board.watch_add(req.name, req.code)
