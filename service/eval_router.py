from fastapi import APIRouter, Query

from service import reviews_repo

router = APIRouter(prefix="/api/eval")


@router.get("/offline")
async def offline_eval_runs(limit: int = Query(default=10, ge=1, le=50)):
    """Golden-dataset benchmark runs, newest first. The newest carries the
    per-case breakdown (what was expected, what was caught or missed)."""
    return {"runs": reviews_repo.get_offline_eval_runs(limit)}
