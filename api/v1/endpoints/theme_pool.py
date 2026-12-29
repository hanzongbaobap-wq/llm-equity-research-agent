# -*- coding: utf-8 -*-
"""主题热点研究池端点: 概念全池策略分桶(复刻 aiwuchuan 主题热点研究池 v1)。"""
from fastapi import APIRouter, Query

from src.services import theme_pool

router = APIRouter()


@router.get("/pool")
def pool(
    top: int = Query(15, description="每桶条数上限"),
    force: bool = Query(False, description="强制刷新(跳过5分钟缓存)"),
):
    """概念全池分桶: 轮动上行 / 回撤但结构未破 / 高位风险 / 其他。"""
    return theme_pool.get_pool(top_per_bucket=top, force=force)
