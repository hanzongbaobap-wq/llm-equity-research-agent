# -*- coding: utf-8 -*-
"""题材情绪周期端点 (2026-12-26 宝哥令): 全本地零网络依赖。"""
from fastapi import APIRouter

from src.services import mood_cycle_service as svc

router = APIRouter()


@router.get("/cycle")
def cycle():
    """全历史情绪分曲线 + 当前阶段 + 冰点段 + 规则验证结论。"""
    return svc.get_cycle()


@router.get("/boards")
def boards():
    """880 板块指数矩阵: 当日/5日/20日涨幅, 相对上证, 量能状态。"""
    return svc.get_boards()


@router.get("/engine")
def engine():
    """发动机榜: 最近冰点段以来 880 板块相对上证超额排行。"""
    return svc.get_engine()


@router.get("/action")
def action():
    """介入候选: 冰点锚以来活跃股 + 波龙头 + 资金记忆（2026-12-27 补注册, 修复前端 404）。"""
    return svc.get_action()


@router.get("/history")
def history():
    """七年情绪周期全史: 逐周期阶段节点/极值/高度/龙头波/主线板块/梯队(诞生-死亡)。"""
    return svc.get_history()


@router.get("/cycle-detail")
def cycle_detail(idx: int = 0):
    """单周期全景: 逐日情绪分 + 梯队股逐日生命轨迹(初升/加速/断板/反包/补跌) + 共振阵营。"""
    return svc.get_cycle_detail(idx)


@router.get("/cycle-details-all")
def cycle_details_all():
    """全量周期详情(磁盘持久化+增量), 前端一次拉齐后点选零请求。"""
    return svc.get_cycle_details_all()
