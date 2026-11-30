"""D-1: 기관 유형 판정. M 15건 수작업 판정표(tests/eval/labels.json)와 일치해야 한다."""
import json
from pathlib import Path

import pytest

from g2b import institution as I

LABELS = json.loads((Path(__file__).parent / "eval" / "labels.json").read_text())["labels"]
INST = [lab for lab in LABELS if "institution" in lab]
# labels.json 의 evidence 에 적힌 기관명(작은따옴표 안)
NAME = {lab["id"]: lab["evidence"].split("'")[1] for lab in INST}


def test_m15_table_is_complete():
    m15 = [lab for lab in INST if lab["category"].startswith("M")]
    assert len(m15) == 15


@pytest.mark.parametrize("lab", INST, ids=[lab["id"] for lab in INST])
def test_public_matches_manual_table_by_name_only(lab):
    r = I.classify({"dminsttNm": NAME[lab["id"]]})
    assert r["public"] == lab["institution"]["public"], r
    if "regime" in lab["institution"]:
        assert r["regime"] == lab["institution"]["regime"]
    assert r["reason"] and r["kind"]


@pytest.mark.parametrize("name,public,regime", [
    ("대구광역시 북구", True, "지방"),
    ("경기도교육청 경기도용인교육지원청", True, "지방"),
    ("서울교통공사", True, "지방"),
    ("울산광역시버스운송사업조합", False, "기타"),
    ("국토교통부 서울지방국토관리청", True, "국가"),
    ("제5738부대", True, "국가"),
    ("한국토지주택공사 경남지역본부", True, "국가"),
    ("한국수력원자력(주) 고리원자력본부", True, "국가"),
    ("전남대학교", True, "국가"),
    ("서울특별시 서울시립대학교", True, "지방"),
    ("부경대학교 산학협력단", None, None),
    ("한양대학교 에리카산학협력단", False, "기타"),
    ("주식회사 마창대교", False, "기타"),
    ("각 수요기관", None, None),
])
def test_name_rules(name, public, regime):
    r = I.classify({"dminsttNm": name})
    assert (r["public"], r["regime"]) == (public, regime), r


def test_maagse_overrides_name():
    assert I.classify({"dminsttNm": "알수없는기관", "maagSe": "공공"})["public"] is True
    r = I.classify({"dminsttNm": "알수없는기관", "maagSe": "민간"})
    assert r["public"] is False and "민간" in r["reason"]
    r = I.classify({"dminsttNm": "중앙대학교 산학협력단", "maagSe": "공공"})
    assert r["public"] is None and "확인 필요" in r["reason"]  # 충돌은 사람 확인


def test_detail_regime_wins():
    d = {"dmItemMap": {"bfSpecUndsRsnNm": "[지방계약법] 추정가격이 5천만 원 미만인 물품 및 용역"}}
    assert I.classify({"dminsttNm": "한국농어촌공사"}, d)["regime"] == "지방"
    d = {"dmItemList": [{"lcrtTyNm": "국가계약법"}]}
    assert I.classify({"dminsttNm": "대구광역시 북구"}, d)["regime"] == "국가"
    assert I.classify({"dminsttNm": "롯데칠성음료(주)"}, d)["regime"] == "기타"


def test_is_local_replacement():
    assert I.is_local("경상북도교육청") and I.is_local({"dminsttNm": "충청북도 충주시"})
    assert not I.is_local("국토교통부 서울지방국토관리청") and not I.is_local("")
