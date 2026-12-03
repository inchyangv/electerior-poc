"""판정 기준(g2b/policy.toml, g2b/policy.py, docs/판정기준.md) — 기준마다 최소 1개."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from g2b import evalset, policy, priority

NOW = datetime(2026, 12, 1, 9)
CASE = {"nid": "X-000", "grade": "T", "deadline": (NOW + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}
HIGH = {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "agree": True, "n_votes": 2, "legit_reasons": []}
SPEC = "규격서.hwp"


def finding(snippet: str, *, title: str = "냉난방기 구매", source: str = SPEC, grade: str = "T", **kw) -> dict:
    v = {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": grade, "institution": {"public": True, "basis": "list"}, "llm": dict(HIGH), "price": 100_000_000,
         "meta": {"bidNtceNm": title, "cntrctCnclsMthdNm": "일반경쟁"}, "evidence_hash": "h",
         "hits": [{"brand": "LG", "source": source, "snippet": snippet, "role": "requirement", "mandate": True, "models": []}]}
    v.update(kw)
    return v


def level(v: dict, docs: list[tuple[str, str]] | None = None) -> dict:
    v = dict(v)
    v["policy_signals"] = policy.signals(v, docs if docs is not None else [(h["source"], h["snippet"]) for h in v["hits"]])
    return priority.compute(CASE, v, NOW)


def nos(p: dict) -> list[int]:
    return (p.get("policy") or {}).get("nos") or []


def test_policy_toml_has_nine_criteria_with_basis():
    cr = policy.criteria()
    assert [c["no"] for c in cr] == list(range(1, 10))
    for c in cr:
        assert c.get("basis") and c.get("summary") and c.get("name"), c["key"]
        assert c.get("effect", "표시") in policy.EFFECTS


def test_base_case_is_recommended():
    """기준 9: 기본 조건을 다 갖추고 다른 기준에 걸리지 않으면 추천."""
    p = level(finding("실내기·실외기는 엘지전자 제품으로 한다."))
    assert p["level"] == "추천" and nos(p) == [], p


def test_c9_base_conditions_still_apply():
    v = finding("실내기·실외기는 엘지전자 제품으로 한다.", llm={})
    assert level(v)["level"] == "검토"
    v = finding("실내기·실외기는 엘지전자 제품으로 한다.", institution={"public": False, "kind": "사립"})
    assert level(v)["level"] == "참고"


def test_c1_suui_competitive_recommended_one_quote_review():
    head = "공고명: 집기 구매\n낙찰방법: 소액수의견적\n수의계약 사유: 추정가격 2천만원 이상 1억원 이하 물품\n품목: 전동파레트 수량 1"
    snip = "전동 핸드파레트 쌍용리프트 f4-201 제품으로 한다."
    v = finding(snip, meta={"bidNtceNm": "집기 구매", "cntrctCnclsMthdNm": "수의계약"}, price=22_090_000)
    p = level(v, [("00_공고상세.txt", head), (SPEC, snip)])
    assert p["level"] == "추천" and 1 in nos(p) and any("견적 경쟁" in x for x in p["ok"]), p
    p = level({**v, "price": 18_000_000}, [("00_공고상세.txt", head), (SPEC, snip)])
    assert p["level"] == "검토" and any(m.startswith("기준 1:") for m in p["missing"])
    head2 = head.replace("소액수의견적", "수의시담")
    p = level(v, [("00_공고상세.txt", head2), (SPEC, snip)])
    assert p["level"] == "검토" and "1인 견적" in " ".join(p["missing"])


def test_c2_mandate_with_equiv_goes_to_review_but_same_maker_equiv_does_not():
    snip = "응찰자는 반드시 모델 및 규격을 준수하여야 한다. 콜서버 삼성전자 IPX-S550P2"
    doc = snip + "\n7. 성능: 상기 제품은 동등 이상의 성능을 보장하는 제품이어야 한다."
    p = level(finding(snip), [(SPEC, doc)])
    assert p["level"] == "검토" and 2 in nos(p) and "강제 문구" in " ".join(p["missing"]), p
    doc = snip + "\n동일 제조사의 동등 이상의 제품을 납품하여야 한다."
    p = level(finding(snip), [(SPEC, doc)])
    assert p["level"] == "추천" and 2 not in nos(p), p
    doc = snip + "\n본 기기에 명기된 재료 및 부품은 KS규격품 또는 동등이상의 재료를 사용해야 한다."
    assert 2 not in nos(level(finding(snip), [(SPEC, doc)]))  # 재료 규격의 동등 이상은 상표 대체 허용이 아님


def test_c3_single_model_item_categories_and_toml_switch(tmp_path):
    # 기본 범주는 의료기기뿐이다(법령상 예외 근거가 있는 범주). 악기는 기본으로 꺼져 있어 추천으로 남는다
    snip = "플루트 야마하 YFL-222 제품으로 한다."
    p = level(finding(snip, title="의령초등학교 오케스트라 악기 구매"))
    assert p["level"] == "추천" and 3 not in nos(p)
    snip = "Consist of 1 Rotem Sigma analyzer"
    p = level(finding(snip, title="의료장비 2종 구매"))
    assert 3 in nos(p) and p["level"] == "검토"
    # policy.toml 에서 끄면 추천으로 돌아온다
    src = policy.POLICY_TOML.read_text()
    alt = tmp_path / "policy.toml"
    alt.write_text(src.replace("[c3_single_model_items]\nno = 3\nname = \"단일 모델이 흔한 품목\"\nenabled = true",
                               "[c3_single_model_items]\nno = 3\nname = \"단일 모델이 흔한 품목\"\nenabled = false"))
    cfg = policy.load(alt)
    v = finding(snip, title="의료장비 2종 구매")
    assert policy.evaluate(v, policy.signals(v, [(SPEC, snip)], cfg), cfg)["cap"] is None


def test_c4_internal_selection_is_marked_not_downgraded():
    snip = "위 제품은 물품선정위원회를 통하여 선정된 제품으로 반드시 상기 제품으로 납품한다. 삼화정밀 KKK-8300"
    p = level(finding(snip, title="강화도어 힌지 구매"))
    assert p["level"] == "추천" and 4 in nos(p)
    assert any("내부 선정 절차 언급 — 법정 예외 아님" in x for x in p["ok"])


def test_c5_prespec_only_evidence_goes_to_review():
    snip = "전기히트펌프 실내기·실외기는 PC통신 호환되어 자동(중앙)제어가 가능한 엘지전자 제품으로 한다."
    v = finding(snip, source="발주계획_시방서.hwpx")
    v["hits"].append({**v["hits"][0], "source": "사전규격/시방서.hwpx"})
    p = level(v)
    assert p["level"] == "검토" and 5 in nos(p) and "고쳐졌을 수 있음" in " ".join(p["missing"])
    # 본 공고 시방서가 상표를 뺀 문장으로 고쳐졌으면(영월 쌍룡중) 사전규격 전용 근거
    fixed = [("발주계획_시방서.hwpx", snip), ("시방서.hwp", snip.replace("엘지전자 ", ""))]
    v["hits"][0]["matched"] = v["hits"][1]["matched"] = "엘지전자"
    assert 5 in nos(level(v, fixed))
    # LLM 선별 인용이 사전규격 파일을 가리켜도 본 공고 내역서에 같은 모델이 있으면 해당 없음(충주 수안보)
    s = finding("x", source="사전규격/규격서.pdf")
    s["hits"] = []
    s["reasons"] = ["LLM 선별: 구매 품목 '실내기' 에  AM110BN4DBH1 지정 — [사전규격/규격서.pdf] 냉방 AM110BN4DBH1 대 7"]
    s["llm"] = {**HIGH, "quotes": [{"file": "사전규격/규격서.pdf", "text": "냉방11.0/난방12.8kw AM110BN4DBH1 대 7"}]}
    docs = [("사전규격/규격서.pdf", "냉방11.0/난방12.8kw AM110BN4DBH1 대 7"), ("공내역서.xlsx", "모델명 AM110BN4DBH1 7")]
    assert 5 not in nos(level(s, docs))
    assert 5 in nos(level(s, docs[:1]))
    v["hits"].append({**v["hits"][0], "source": "시방서.hwp"})  # 본 공고 첨부에도 근거 히트가 있으면 해당 없음
    assert 5 not in nos(level(v))


def test_c6_private_agent_is_reference():
    p = level(finding("트랙터 대동 제품으로 한다.", title="백수 학산1리 마을 농기계 구입 지원-민간대행"))
    assert p["level"] == "참고" and 6 in nos(p)


def test_c7_install_manual_context_goes_to_review():
    doc = ("냉매배관은 가능한 한 구부러지는 부분을 적게 한다. 반드시 LG에서 개발된 분지관 세트를 사용해야 한다. "
           "실외기 전원 접지선은 다음에서 정하는 것을 사용하세요.")
    snip = "반드시 LG에서 개발된 분지관 세트를 사용해야 한다."
    p = level(finding(snip), [(SPEC, doc)])
    assert p["level"] == "검토" and 7 in nos(p), p
    # 설치 문맥이 없는 제품 소개의 '시리즈'는 기준 7 이 아니다
    doc2 = "플루트 WO 시리즈로 세대교체가 이루어지면서 음색이 좋아졌다. 야마하 YFL-222 제품으로 한다."
    assert 7 not in nos(level(finding("야마하 YFL-222 제품으로 한다.", title="악기"), [(SPEC, doc2)]))


def test_c8_existing_equipment_vs_performance_compat():
    low = {**HIGH, "verdict": "위반 가능성 낮음", "agree": True, "legit_reasons": ["기존 설비 호환"]}
    # 성능 요구의 호환만 있음: LLM 이 '기존 설비 호환'으로 낮게 봐도 참고가 아니라 검토
    snip = "실내기·실외기는 PC통신 호환(100%)되어 자동(중앙)제어가 가능한 엘지전자 제품으로 한다."
    p = level(finding(snip, llm=low))
    assert p["level"] == "검토" and 8 in nos(p) and "기존 설비 문장이 없어" in " ".join(p["missing"]), p
    # LLM 높음이면 그대로 추천(호환 문구만으로는 정당 사유 아님)
    assert level(finding(snip))["level"] == "추천"
    # 기존 설비가 있다는 문장 + LLM 정당 사유 → 참고
    snip2 = "실내기는 기존에 설치된 냉난방기 제품과 제어 및 운영상 호환이 가능한 엘지전자 제품이어야 한다."
    p = level(finding(snip2, llm=low))
    assert p["level"] == "참고" and 8 in nos(p)
    # 기존 설비 문장은 있는데 LLM 은 정당 사유로 안 봄 → 검토
    p = level(finding(snip2))
    assert p["level"] == "검토" and 8 in nos(p)


def test_m_grade_skips_brand_criteria():
    v = finding("NVIDIA H200 또는 동등 이상", grade="M", source="사전규격/규격서.hwp")
    p = level(v)
    assert 2 not in nos(p) and 5 not in nos(p)


def test_policy_lines_shown_on_card_and_review_memo(tmp_path, monkeypatch):
    from g2b import config, letter

    snip = "위 제품은 물품선정위원회를 통하여 선정된 제품으로 반드시 상기 제품으로 납품한다. 삼화정밀 KKK-8300"
    v = finding(snip, title="강화도어 힌지 구매")
    v["policy_signals"] = policy.signals(v, [(SPEC, snip)])
    r = {"case": {**CASE, "status": "검토대기", "title": "강화도어", "agency": "서울시교육청"}, "finding": v,
         "p": priority.compute(CASE, v, NOW)}
    c = priority.card(r)
    assert any(x.startswith("기준 4(표시)") for x in c["policy"])
    monkeypatch.setattr(letter, "RAW", tmp_path / "raw")
    monkeypatch.setattr(letter, "DETAIL", tmp_path / "detail")
    monkeypatch.setattr(letter, "NOTICES", tmp_path / "notices.jsonl")
    letter.write_letters("R26BK00000009-000", v, ("agency",), config.Config(), out_root=tmp_path / "letters")
    memo = (tmp_path / "letters" / "R26BK00000009-000" / "review.md").read_text()
    assert "## 적용된 판정 기준" in memo and "기준 4 기관 내부 선정 절차 언급" in memo
    assert "## 보내기 전에 볼 것" in memo and "(기준 4)" in memo


def test_apply_all_stores_signals(tmp_path):
    import json

    fp = tmp_path / "f.json"
    v = finding("엘지전자 제품으로 한다.", title="백수 마을 농기계 구입 지원-민간대행")
    fp.write_text(json.dumps({"N-1": v, "N-2": {"grade": "-", "meta": {}}}, ensure_ascii=False))
    st = policy.apply_all(fp, docs_fn=lambda nid, title: [(SPEC, "엘지전자 제품으로 한다.")])
    got = json.loads(fp.read_text())
    assert st["candidates"] == 1 and got["N-1"]["policy_signals"]["private_agent"] and "policy_signals" not in got["N-2"]
    assert policy.apply_all(fp, docs_fn=lambda *a: [(SPEC, "x")])["kept"] == 1  # 근거가 같으면 다시 계산하지 않음


def test_evalset_policy_metrics():
    labels = [{"id": "a", "split": "fresh", "policy_expect": "추천"}, {"id": "b", "split": "fresh", "policy_expect": "검토"},
              {"id": "c", "split": "week", "policy_expect": "추천"}, {"id": "d", "split": "week"}]
    pred = {"a": {"level": "추천"}, "b": {"level": "참고"}, "c": {"level": "검토"}, "d": {"level": "추천"}}
    s = evalset.score_policy_splits(labels, pred)
    a = s["all"]
    assert a["추천"]["tp"] == 1 and a["추천"]["fp"] == 1 and a["추천"]["fn"] == 1
    assert a["추천·검토 재현율"]["recall"] == pytest.approx(2 / 3)
    assert s["fresh"]["추천"]["precision"] == 1.0 and s["week"]["추천"]["precision"] == 0.0


def test_labels_have_policy_expect_for_positive_and_borderline():
    doc = evalset.load_labels()
    sel = [x for x in doc["labels"] if x["expect"] in ("A", "T", "S") or x.get("actionable") is True or x.get("borderline")]
    assert sel and all(x.get("policy_expect") in evalset.POLICY_LEVELS for x in sel)


def test_c2_notice_level_equiv_counts_but_defect_exchange_does_not():
    snip = "Aerospray Gram Slide Stainer/Model7322 제품으로 한다."
    notice = "입찰참가자격: 공고된 제품규격서(사양서)에 기재된 내용과 동등 이상의 물품공급이 가능한 업체"
    p = level(finding(snip), [(SPEC, snip), ("1. 입찰공고문.hwp", notice)])
    assert 2 in nos(p) and p["level"] == "검토"
    notice2 = "하자 발생 시 동등 이상의 신제품으로 교환하여야 한다."
    assert 2 not in nos(level(finding(snip), [(SPEC, snip), ("1. 입찰공고문.hwp", notice2)]))
