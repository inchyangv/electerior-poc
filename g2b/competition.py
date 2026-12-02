"""중소기업자간 경쟁제품 지정 목록(세부품명번호 10자리 → 품명·비고).

M(경쟁제품인데 직접생산 확인 요구 누락) 판정의 전제다. 목록이 비면 M 이 하나도 나오지 않으므로
없을 때 빈 목록으로 넘어가지 않고 CompetitionListMissing 을 낸다.

  우선순위: data/competition_products_2026.json(로컬에서 새로 받은 것) → g2b/refdata/competition_products_2026.json(저장소)
  갱신: .venv/bin/python scripts/fetch_competition_products.py
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "competition_products_2026.json"
LOCAL = ROOT / "data" / NAME
REFDATA = Path(__file__).with_name("refdata") / NAME
MIN_ITEMS = 100  # 2026 지정 목록은 600개 남짓. 이보다 적으면 받기가 잘못된 것으로 본다

_cache: dict | None = None


class CompetitionListMissing(RuntimeError):
    pass


def source() -> Path | None:
    for p in (LOCAL, REFDATA):
        if p.exists():
            return p
    return None


def load(refresh: bool = False) -> dict:
    global _cache
    if _cache is not None and not refresh:
        return _cache
    p = source()
    if p is None:
        raise CompetitionListMissing(f"경쟁제품 지정 목록이 없음({REFDATA}) — scripts/fetch_competition_products.py 로 받기")
    try:
        d = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise CompetitionListMissing(f"경쟁제품 지정 목록을 읽지 못함({p}): {e}") from e
    if not isinstance(d, dict) or len(d) < MIN_ITEMS:
        raise CompetitionListMissing(f"경쟁제품 지정 목록이 {len(d) if isinstance(d, dict) else 0}개뿐({p}) — 다시 받기")
    _cache = d
    return d


def info() -> dict:
    """doctor 용: 경로·품목 수·수정일 또는 오류."""
    p = source()
    try:
        n = len(load(refresh=True))
    except CompetitionListMissing as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "path": str(p), "count": n,
            "updated": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d")}
