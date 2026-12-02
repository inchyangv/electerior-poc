"""LLM 선별(재현율 보강): 사전 필터·선별 결과 반영. 실제 LLM 호출 없음."""
from g2b import screen


def F(grade="-", public=True):
    return {"grade": grade, "institution": {"public": public}, "meta": {"bidNtceNm": "x"}}


def test_prefilter_catches_unknown_brand_with_model():
    docs = [("규격서.pdf", "1. 모델: GIGABYTE AORUS MASTER 16 6ZJ 64GB램"), ("스위치 규격서.pdf", "Aruba Instant On 1960 12XGT 4SFP+ Switch")]
    ok, why = screen.prefilter(F(), docs)
    assert ok and any("GIGABYTE" in w for w in why) and any("Aruba" in w for w in why)


def test_prefilter_skips_rule_graded_private_and_noise():
    docs = [("규격서.pdf", "모니터 LG전자 27UP850N")]
    assert not screen.prefilter(F(grade="A"), docs)[0]
    assert not screen.prefilter(F(public=False), docs)[0]
    assert screen.prefilter(F(public=False), docs, include_private=True)[0]
    # 발주계획 번호·해시·단위만 있는 줄은 후보가 아니다
    noise = [("00_공고상세.txt", "발주계획: R26DD20945137 식품로봇 (자체조달)"), ("내역서.xlsx", "590D04ADF18AC8F5C750E3F9 010109 AC220V 16GB")]
    assert not screen.prefilter(F(), noise)[0]


def test_promote_makes_low_confidence_s_with_reason():
    f = {"grade": "-", "reasons": [], "counter_signals": []}
    r = {"promote": True, "screen": {"item": "스위치", "brand": "Aruba", "model": "1960", "file": "규격서.pdf", "quote": "Aruba Instant On 1960"},
         "llm": {"ok": True, "verdict": "위반 가능성 높음", "agree": True, "n_votes": 2}}
    g = screen.promote(f, r)
    assert g["grade"] == "S" and g["confidence"] == "low" and any("LLM 선별" in x for x in g["reasons"]) and g["llm"]["agree"]
    assert screen.promote(f, {"promote": False}) is f


def test_screen_without_backend_is_none(monkeypatch):
    from g2b import llm_judge
    monkeypatch.setattr(llm_judge, "available", lambda: False)
    assert screen.screen("R1", F(), [("규격서.pdf", "Aruba 1960 12XGT")]) is None
    r = screen.run("R1", F(), [("규격서.pdf", "모델: Aruba Instant On 1960 12XGT")])
    assert r["prefilter"] and r["screen"] is None and not r["promote"]


def test_daily_cap(monkeypatch, tmp_path):
    from g2b import llm_judge
    monkeypatch.setattr(llm_judge, "CACHE", tmp_path)
    monkeypatch.setenv("G2B_SCREEN_DAILY_CAP", "2")
    assert screen._usage_ok() and screen._usage_ok() and not screen._usage_ok()


def test_prefilter_skips_negotiated_and_mas():
    # N-8: 수의계약은 정당 사유가 게시됐거나 제품 단위 구매가 당연한 품목일 때만 뺀다
    docs = [("00_공고상세.txt", "공고명: x\n계약방법:  / 낙찰방법: 수의시담"), ("규격서.pdf", "모니터 LG전자 27UP850N")]
    assert screen.prefilter(F(), docs)[0]
    legit = [("00_공고상세.txt", "공고명: x\n계약방법:  / 낙찰방법: 수의시담\n수의계약 사유: 특허제품(제10-1234567호)"), docs[1]]
    assert not screen.prefilter(F(), legit)[0]
    sw = {**F(), "meta": {"bidNtceNm": "실습장치 및 소프트웨어(CNC시뮬레이터) 구매", "cntrctCnclsMthdNm": "수의계약"}}
    assert not screen.prefilter(sw, docs)[0]
    quote_only = [docs[0], ("4-1. 견적서.pdf", "헤비패딩 밀레94116 블랙 124")]  # 업체 견적서 속 상표는 규격 지정이 아님
    assert not screen.prefilter(F(), quote_only)[0]
    f = F(); f["meta"] = {"bidNtceNm": "우수조달물품(2022208) 제3자단가계약"}
    assert not screen.prefilter(f, [("규격서.pdf", "모니터 LG전자 27UP850N")])[0]

