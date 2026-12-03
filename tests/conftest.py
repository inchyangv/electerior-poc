"""시험 공통: 외부 사이트에 접속하지 않는다."""
import os

os.environ.setdefault("G2B_LINKED", "0")  # 파이프라인 시험에서 연계기관 원문 수집(외부 접속) 끄기

import pytest


@pytest.fixture(autouse=True)
def _isolated_llm_cache(tmp_path, monkeypatch):
    """시험이 실제 data/llm_cache(판정 캐시·하루 사용량)를 읽거나 쓰지 않게 한다."""
    from g2b import llm_judge

    monkeypatch.setattr(llm_judge, "CACHE", tmp_path / "llm_cache")
