"""D-1: 기관 유형 판정. M 15건 수작업 판정표(tests/eval/labels.json)와 일치해야 한다."""
import json
from pathlib import Path

import pytest

from g2b import institution as I

LABELS = json.loads((Path(__file__).parent / "eval" / "labels.json").read_text())["labels"]
INST = [lab for lab in LABELS if "institution" in lab and lab.get("split", "dev") == "dev"]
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
    ("충청북도 충북도립대학교 산학협력단", None, None),  # 도립(공립) 대학 산학협력단 — 사립으로 떨어지면 안 됨
    ("한양대학교 에리카산학협력단", False, "기타"),
    ("주식회사 마창대교", False, "기타"),
    ("각 수요기관", None, None),
])
def test_name_rules(name, public, regime):
    r = I.classify({"dminsttNm": name})
    assert (r["public"], r["regime"]) == (public, regime), r


def test_maagse_is_ignored():
    # maagSe 는 '공공조달 공고 vs 민간 이용 공고' 구분 — 기관 판정에 쓰지 않는다
    for se in ("공공", "민간"):
        assert I.classify({"dminsttNm": "중앙대학교 산학협력단", "maagSe": se})["public"] is False
        assert I.classify({"dminsttNm": "대구광역시 북구", "maagSe": se})["public"] is True
        assert I.classify({"dminsttNm": "알수없는기관", "maagSe": se})["public"] is None


def test_welfare_facilities_are_private():
    for n in ("대치노인복지관", "원주종합사회복지관", "○○지역아동센터"):
        assert I.classify({"dminsttNm": n})["public"] is False, n


def test_official_lists_loaded():
    d = I._lists()
    assert len(d["names"]) > 1000 and "서울특별시" in d["sido"]
    meta = __import__("json").loads(I.REFDATA.read_text())
    for k in ("alio", "local_enterprises", "local_invested", "univ", "bjd", "law"):
        x = meta["lists"][k]
        assert x["count"] > 0 and x["source"], k


@pytest.mark.parametrize("name,inst_type,public,basis,kind_part", [
    ("한국지역난방공사 양산지사", "소110004", True, "list", "공기업"),
    ("(주)강원랜드", "", True, "list", "공기업"),
    ("한국수력원자력(주) 고리원자력본부", "소110004", True, "list", "공기업"),
    ("한국해양과학기술원 부설 선박해양플랜트연구소", "", True, "list", "기타공공기관"),
    ("서울교통공사", "소110007", True, "list", "지방공사"),
    ("재단법인 전북테크노파크", "소110008", False, "list", "출자·출연"),
    ("한국과학기술정보연구원", "소110008", False, "list", "목록에 없음"),
    ("금융감독원", "소110008", False, "list", "목록에 없음"),
    ("전남대학교", "소110003", True, "list", "국립"),
    ("건국대학교", "소110003", False, "list", "사립"),
    ("서울대학교산학협력단", "소110008", None, "list", "산학협력단"),
    ("대구광역시 북구", "소110002", True, "list", "지방자치단체"),
    ("경기도교육청 경기도용인교육지원청", "소110003", True, "list", "교육청"),
    ("경기도교육청 경기도이천교육지원청 이천중학교", "소110003", True, "nara", "공립학교"),
    ("서울특별시교육청 세명컴퓨터고등학교", "소110008", False, "nara", "사립학교"),
    ("국가유산청 국립문화유산연구원", "소110001", True, "nara", "국가기관"),
    ("재단법인원주미래산업진흥원", "소110010", False, "list", "출자·출연"),
    ("○○출연재단", "소110010", False, "nara", "출자·출연"),
    ("○○공단", "소110006", None, "nara", "알리오 목록 불일치"),
])
def test_list_and_nara_basis(name, inst_type, public, basis, kind_part):
    r = I.classify({"dminsttNm": name, "instType": inst_type})
    assert (r["public"], r["basis"]) == (public, basis) and kind_part in r["kind"], r


def test_confirmed_public_has_no_estimate_wording():
    """send.py 는 '추정'·'대조 필요'를 보류 사유로 쓴다 — 목록·소관구분으로 확인된 공공기관에는 그 문구가 없어야 한다."""
    import re
    for name, t in [("한국지역난방공사 양산지사", "소110004"), ("대구광역시 북구", "소110002"), ("전남대학교", "소110003"),
                    ("경기도교육청", "소110003"), ("국가유산청 국립문화유산연구원", "소110001")]:
        r = I.classify({"dminsttNm": name, "instType": t})
        assert r["public"] is True and not re.search(r"추정|보이는|대조 필요", f"{r['kind']} {r['reason']}"), r
    r = I.classify({"dminsttNm": "한국○○진흥원"})
    assert r["public"] is True and "추정" in r["reason"]  # 이름 규칙만으로 공공 → 추정 표시


def test_holdout_institution_labels():
    """holdout 라벨의 기관 판정(수요기관명은 notices.jsonl 에서) — 데이터가 있을 때만."""
    import json
    from g2b import evalset
    notices = evalset._notices()
    labs = [lab for lab in LABELS if lab.get("split", "dev") != "dev" and "institution" in lab and lab["id"] in notices]
    if not labs:
        pytest.skip("수집 데이터 없음")
    bad = [lab["id"] for lab in labs
           if I.classify(notices[lab["id"]], evalset._detail(lab["id"]))["public"] not in (lab["institution"]["public"], None)]
    assert not bad, bad


def test_detail_regime_wins():
    d = {"dmItemMap": {"bfSpecUndsRsnNm": "[지방계약법] 추정가격이 5천만 원 미만인 물품 및 용역"}}
    assert I.classify({"dminsttNm": "한국농어촌공사"}, d)["regime"] == "지방"
    d = {"dmItemList": [{"lcrtTyNm": "국가계약법"}]}
    assert I.classify({"dminsttNm": "대구광역시 북구"}, d)["regime"] == "국가"
    assert I.classify({"dminsttNm": "롯데칠성음료(주)"}, d)["regime"] == "기타"


def test_is_local_replacement():
    assert I.is_local("경상북도교육청") and I.is_local({"dminsttNm": "충청북도 충주시"})
    assert not I.is_local("국토교통부 서울지방국토관리청") and not I.is_local("")


# ---------------------------------------------------------------- 감사 11: 접두·토큰 일치만으로 별도 조직을 공공기관으로 확정하지 않는다


@pytest.mark.parametrize("name,inst_type", [
    ("서울대학교 총동창회", "소110008"),
    ("한국전력공사 노동조합", "소110008"),
    ("서울대학교병원 노동조합", ""),
    ("한국지역난방공사 상조회", ""),
    ("서울교통공사 노동조합", ""),
    ("한국수력원자력(주) 협력업체 ○○산업(주)", ""),
])
def test_separate_org_with_list_name_prefix_is_not_confirmed(name, inst_type):
    r = I.classify({"dminsttNm": name, "instType": inst_type})
    assert r["public"] is not True, r


@pytest.mark.parametrize("name,inst_type", [
    ("한국지역난방공사 양산지사", "소110004"),
    ("한국수력원자력(주) 고리원자력본부", "소110004"),
    ("한국농어촌공사 경남지역본부 창녕지사", "소110005"),
    ("한국해양과학기술원 부설 선박해양플랜트연구소", ""),
    ("국방부 한국국방연구원", ""),
    ("서울교통공사", "소110007"),
])
def test_subunits_of_listed_body_stay_confirmed(name, inst_type):
    r = I.classify({"dminsttNm": name, "instType": inst_type})
    assert r["public"] is True and r["basis"] == "list", r


def test_list_vs_nara_conflict_is_held():
    # 목록은 공기업인데 나라장터 소관구분은 '기타기관' — 같은 기관인지 사람이 확인
    r = I.classify({"dminsttNm": "한국지역난방공사 사내근로복지기금", "instType": "소110008"})
    assert r["public"] is not True
