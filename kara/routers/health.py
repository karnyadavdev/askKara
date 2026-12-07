from fastapi import APIRouter, Depends

from kara.config import Settings, get_settings
from kara.scraper.search import search_key_pool_status

router = APIRouter(tags=["health"])


@router.get("/health")
@router.get("/api/health")
async def health(settings: Settings = Depends(get_settings)) -> dict:
    return {
        "status": "ok",
        "llm_ready": settings.llm_ready,
        "llm_chain": list(settings.llm_chain),
        "yada_ready": settings.yada_ready,
        "yada_mode": settings.yada_mode,
        "auth_required": settings.auth_required,
        "search_enabled": settings.search_enabled,
        "search_provider": settings.search_provider,
        "search_providers": list(settings.search_providers),
        "serper_key_count": len(settings.serper_api_keys) or (1 if settings.serper_api_key else 0),
        "search_key_pool": search_key_pool_status(),
    }
