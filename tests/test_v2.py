"""v2(구조화 추출 + 결정 규칙) 시험: LLM 호출 없이 추출 결과 → 결정 규칙, 검증, 예시 누출 방지, 우선순위·등록 연결."""
from g2b import decide, exemplars, extractor, pipeline, priority, v2

DOCS = [("규격서.hwp", "1. 품명 및 수량\n빔프로젝터 엡손 EB-L895U 1대\n밝기 8000 안시\n빔프로젝터는 엡손 제품으로 한다.\n기존 설치된 엡손 장비와 호환되어야 한다.\n"),
        ("공고문.hwp", "입찰참가자격: 직접생산확인증명서를 소지한 자\n본 규격은 동등 이상의 제품도 인정한다.\n")]


def _ext(**kw):
    base = {"items": [{"name": "빔프로젝터", "qty": "1", "nature": "완제품·장비"}],
            "mentions": [{"cand_id": "M1", "item": "빔프로젝터", "brand": "엡손", "model": "EB-L895U", "file": "규격서.hwp",
                          "quote": "빔프로젝터 엡손 EB-L895U 1대", "role": "요구 규격", "mandate_quote": "", "closed_list": False}],
            "equivalence": [], "justifications": [], "qualification": {"direct_production": False, "sme_competition": False,
                                                                       "manufacturer_only": False, "quote": ""},
            "contract": {"method": "경쟁입찰", "suui_reason_quote": ""}, "item_list_table": False}
    base.update(kw)
    return extractor.verify(base, DOCS)


def test_single_designation_is_violation_and_deterministic():
    e = _ext()
    d1, d2 = decide.decide(e, {}, DOCS), decide.decide(e, {}, DOCS)
    assert d1 == d2
    assert d1["level"] == "위반" and d1["grade"] == "S"
    assert "엡손" in d1["violating"]


def test_unverified_requirement_quote_is_dropped():
    e = _ext(mentions=[{"cand_id": "", "item": "빔프로젝터", "brand": "소니", "model": "VPL-X1", "file": "규격서.hwp",
                        "quote": "빔프로젝터 소니 VPL-X1 1대", "role": "요구 규격", "mandate_quote": "", "closed_list": False}])
    assert e["mentions"] == [] and e["dropped"]
    assert decide.decide(e, {}, DOCS)["level"] == "해당 없음"


def test_direct_equivalence_clears_but_unverified_one_only_lowers_to_border():
    eq = {"cand_id": "E1", "file": "공고문.hwp", "quote": "본 규격은 동등 이상의 제품도 인정한다.", "scope": "이 품목에 직접", "applies_to_item": ""}
    assert decide.decide(_ext(equivalence=[eq]), {}, DOCS)["level"] == "해당 없음"
    bad = {**eq, "quote": "원문에 없는 동등 이상 문장입니다 정말로"}
    assert decide.decide(_ext(equivalence=[bad]), {}, DOCS)["level"] == "경계"


def test_general_clause_border_unless_mandate():
    gen = {"cand_id": "E1", "file": "공고문.hwp", "quote": "본 규격은 동등 이상의 제품도 인정한다.", "scope": "문서 전체 일반 조항", "applies_to_item": ""}
    assert decide.decide(_ext(equivalence=[gen]), {}, DOCS)["level"] == "경계"
    m = _ext(equivalence=[gen])
    m["mentions"][0]["closed_list"] = True  # 닫는 표현이 인용에 없으면 강제로 보지 않는다
    assert decide.decide(m, {}, DOCS)["level"] == "경계"
    m["mentions"][0]["quote"] = "빔프로젝터는 엡손 제품으로 한다."
    d = decide.decide(m, {}, DOCS)
    assert d["level"] == "위반" and d["grade"] == "T"


def test_nature_item_list_and_justification_exclusions():
    e = _ext(items=[{"name": "빔프로젝터", "qty": "1", "nature": "소모품"}])
    assert decide.decide(e, {}, DOCS)["level"] == "해당 없음"
    assert decide.decide(_ext(item_list_table=True), {}, DOCS)["level"] == "해당 없음"
    j = {"type": "기존 설비 호환·증설", "item": "빔프로젝터", "file": "규격서.hwp", "quote": "기존 설치된 엡손 장비와 호환되어야 한다."}
    assert decide.decide(_ext(justifications=[j]), {}, DOCS)["level"] == "해당 없음"
    # 기존 설비가 문장에 없는 '호환'·특허 표기는 그것만으로 지정을 정당화하지 않는다(경계)
    j2 = {**j, "quote": "빔프로젝터 엡손 EB-L895U 1대"}
    assert decide.decide(_ext(justifications=[j2]), {}, DOCS)["level"] == "경계"


def test_rule_cross_check_lowers_to_border():
    f = {"hits": [{"brand": "엡손", "matched": "엡손", "models": [], "role": "component_maker"}]}
    assert decide.decide(_ext(), f, DOCS)["level"] == "경계"


def test_lenient_ignores_equivalence():
    eq = {"cand_id": "E1", "file": "공고문.hwp", "quote": "본 규격은 동등 이상의 제품도 인정한다.", "scope": "이 품목에 직접", "applies_to_item": ""}
    assert decide.decide(_ext(equivalence=[eq]), {}, DOCS, lenient=True)["level"] == "위반"


def test_combine_requires_both_and_same_brand():
    a = {"level": "위반", "grade": "S", "violating": ["엡손"]}
    b = {"level": "위반", "grade": "T", "violating": ["엡손"]}
    c = {"level": "위반", "grade": "S", "violating": ["소니"]}
    assert decide.combine([a, b]) == {"level": "위반", "grade": "S", "agree": True, "levels": ["위반", "위반"], "violating": ["엡손"]}
    assert decide.combine([a, c])["level"] == "경계"
    assert decide.combine([a, {"level": "해당 없음", "grade": None, "violating": []}])["agree"] is False


def test_exemplars_exclude_target_and_split():
    exs = exemplars.select("빔프로젝터 엡손 EB-L895U", k=5, exclude_ids={"R26BK01820823-000"}, exclude_splits={"holdout2"})
    assert exs
    assert all(e["split"] != "holdout2" and not e["id"].startswith("R26BK01820823") for e in exs)
    fam = exemplars.select("빔프로젝터", k=8, exclude_splits={"holdout"})
    assert all(not e["split"].startswith("holdout_") for e in fam)
    assert "공문 대상" in exemplars.render(exs)


def test_exemplars_env_exclusion(monkeypatch):
    monkeypatch.setenv("G2B_EXEMPLAR_EXCLUDE_SPLITS", "recall,week")
    assert all(e["split"] not in ("recall", "week") for e in exemplars.select("냉난방기 LG", k=8))
    monkeypatch.setenv("G2B_EXEMPLARS", "0")
    assert exemplars.select("냉난방기", k=3) == []


def test_build_evidence_numbers_candidates():
    f = {"meta": {"bidNtceNm": "빔프로젝터 구매"}}
    ex, mc, ec = extractor.build_evidence(f, DOCS)
    assert any("EB-L895U" in line for _, _, line in mc)
    assert any("동등 이상" in line for _, _, line in ec)
    assert ex


def _finding(level="위반", agree=True, grade="S", **kw):
    f = {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": grade, "institution": {"public": True, "basis": "list"}, "meta": {}, "evidence_hash": "h",
         "hits": [{"source": "규격서.pdf", "snippet": "빔프로젝터 EB-L895U를 납품해야 한다.", "models": ["EB-L895U"]}],
         "v2": {"stage": "2차", "evidence_hash": "h", "final": {"level": level, "agree": agree, "reasons": ["위반: x"]}}}
    f.update(kw)
    return f


def test_priority_v2_paths():
    case = {"deadline": "2099-01-01 10:00"}
    assert priority.compute(case, _finding(), model="v2")["level"] == "추천"
    assert priority.compute(case, _finding(level="경계", agree=False), model="v2")["level"] == "검토"
    assert priority.compute(case, _finding(level="해당 없음"), model="v2")["level"] == "참고"
    assert priority.compute(case, _finding(grade_rule="B"), model="v2")["level"] == "검토"
    # v1 경로는 그대로(LLM 판정 없음 → 검토)
    assert priority.compute(case, _finding(), model="v1")["level"] == "검토"


def test_apply_to_finding_promotes_and_registers():
    r = {"stage": "2차", "final": {"level": "위반", "grade": "S", "agree": True, "reasons": ["위반: 엡손"],
                                   "quotes": [{"file": "규격서.hwp", "text": "빔프로젝터 엡손 EB-L895U 1대", "brand": "엡손",
                                               "model": "EB-L895U", "mandate_quote": ""}]}}
    f = v2.apply_to_finding({"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "-", "hits": [], "institution": {"public": True, "basis": "nara"}}, r)
    assert f["grade"] == "S" and f["v2_promoted"] and f["grade_rule"] == "-"
    assert f["hits"][0]["snippet"].startswith("빔프로젝터 엡손") and f["hits"][0]["role"] == "requirement"
    reg, skipped = pipeline.select_candidates({"X-000": f})
    assert reg == ["X-000"]
    f2 = v2.apply_to_finding({"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "-", "hits": [], "institution": {"public": True, "basis": "name"}}, r)
    reg, skipped = pipeline.select_candidates({"Y-000": f2})
    assert reg == [] and "공공 확인" in skipped[0]["reason"]


def test_active_follows_env(monkeypatch):
    monkeypatch.setenv("G2B_MODEL", "v2")
    assert v2.active()
    monkeypatch.setenv("G2B_MODEL", "v1")
    assert not v2.active()


def test_eligible_rules():
    f = {"grade": "-", "institution": {"public": True}, "meta": {"bidNtceNm": "빔프로젝터 구매"}}
    assert extractor.eligible(f, DOCS)[0]
    assert not extractor.eligible({**f, "grade": "M"}, DOCS)[0]
    assert not extractor.eligible({**f, "institution": {"public": False}}, DOCS)[0]
    assert not extractor.eligible({**f, "undecidable": "첨부 없음"}, DOCS)[0]
