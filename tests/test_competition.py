"""경쟁제품 지정 목록: 저장소에 포함, 없거나 너무 적으면 오류(M 판정이 조용히 꺼지지 않게)."""
import json

import pytest

from g2b import competition


def test_repo_list_is_present_and_sane():
    d = competition.load(refresh=True)
    assert len(d) >= competition.MIN_ITEMS
    assert d["4321150701"]["name"] == "데스크톱컴퓨터"


def test_missing_list_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(competition, "_cache", None)
    monkeypatch.setattr(competition, "LOCAL", tmp_path / "none1.json")
    monkeypatch.setattr(competition, "REFDATA", tmp_path / "none2.json")
    with pytest.raises(competition.CompetitionListMissing):
        competition.load(refresh=True)
    assert competition.info()["ok"] is False


def test_too_small_list_raises_and_local_overrides(monkeypatch, tmp_path):
    monkeypatch.setattr(competition, "_cache", None)  # 끝나면 시험 전 값으로 되돌린다
    local = tmp_path / "local.json"
    local.write_text(json.dumps({"1234567890": {"name": "x"}}))
    monkeypatch.setattr(competition, "LOCAL", local)
    with pytest.raises(competition.CompetitionListMissing):
        competition.load(refresh=True)
    local.write_text(json.dumps({f"{i:010d}": {"name": str(i)} for i in range(150)}))
    assert len(competition.load(refresh=True)) == 150
