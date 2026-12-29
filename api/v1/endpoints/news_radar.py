# -*- coding: utf-8 -*-
"""全球消息雷达接口."""

from fastapi import APIRouter, HTTPException, Query

from src.services.news_radar import INDUSTRIES, build_radar, get_radar

router = APIRouter()


@router.get("/industries")
async def newsradar_industries():
    """行业清单。"""
    return {'industries': [{'key': k, 'name': v['name']} for k, v in INDUSTRIES.items()]}


@router.get("/refresh")
async def newsradar_refresh(industry: str = Query(..., description="行业 key，见 /industries")):
    """手动刷新：拉取该行业全球新闻、重建时间线（LLM 可用时补中文摘要）。"""
    if industry not in INDUSTRIES:
        raise HTTPException(status_code=404, detail=f"unknown industry: {industry}")
    try:
        return build_radar(industry, force=True)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"news radar build failed: {exc}")


@router.get("/timeline")
async def newsradar_timeline(industry: str = Query(..., description="行业 key，见 /industries")):
    """已入库的时间线（不触发网络抓取）。"""
    if industry not in INDUSTRIES:
        raise HTTPException(status_code=404, detail=f"unknown industry: {industry}")
    return get_radar(industry)


@router.get("/refresh_all")
async def newsradar_refresh_all():
    """一键刷新全部行业（每行业 LLM 摘要预算降为 1 条，控制 token 与时长）。"""
    from src.services.news_radar import INDUSTRIES, build_radar
    out = {}
    for key in INDUSTRIES:
        try:
            r = build_radar(key, force=True, llm_budget=1)
            out[key] = {'name': r.get('name'), 'stories': len(r.get('stories') or [])}
        except Exception as exc:  # noqa: BLE001
            out[key] = {'error': str(exc)[:80]}
    return {'refreshed': out}


@router.post("/translate")
async def newsradar_translate(industry: str = Query(..., description="行业 key"),
                              story_key: str = Query(..., description="事件 key")):
    """按需翻译：LLM 把该事件的英文标题译成中文并补摘要（结果入库缓存，翻一次永久有效）。"""
    from src.services.news_radar import translate_story
    try:
        return translate_story(industry, story_key)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"translate failed: {exc}")
