"""LLM 선별 단계의 일일 파이프라인 연결: 선별 → S 후보(screened) → 2회 판정 → 엄격한 등록 조건·추천 조건."""
import json
from datetime import datetime, timedelta

from g2b import cli, llm_judge, pipeline, priority, screen

HIGH = {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "agree": True, "n_votes": 2, "legit_reasons": []}
PUB = {"public": True, "basis": "list", "kind": "지자체", "reason": ""}


def S(**kw):
    v = {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "S", "screened": True, "confidence": "low", "meta": {"bidNtceNm": "냉난방기 구입"},
         "institution": PUB, "llm": HIGH,
         "screen": {"file": "규격서.hwp", "quote": "납품물품은 LG ABC123 제품으로 한다.", "quote_verified": True}}
    v.update(kw)
    return v


def test_screened_registration_requires_llm_high_and_confirmed_public():
    f = {"N1-000": S(),
         "N2-000": S(institution={**PUB, "basis": "name"}),
         "N3-000": S(institution={"public": None, "basis": "list"}),
         "N4-000": S(llm={**HIGH, "verdict": "위반 가능성 낮음"}),
         "N5-000": S(llm={**HIGH, "agree": False}),
         "N6-000": S(llm=None),
         "N7-000": {**S(), "screened": False}}  # 규칙이 낸 S 는 기존대로
    reg, skipped = pipeline.select_candidates(f)
    assert set(reg) == {"N1-000", "N7-000"}
    why = {x["nid"]: x["reason"] for x in skipped}
    assert set(why) == {"N2-000", "N3-000", "N4-000", "N5-000", "N6-000"}
    assert all(w.startswith("LLM 선별 후보") for w in why.values())
    assert "이름 추정" in why["N2-000"] and "낮음" in why["N4-000"]


def test_screened_recommendation_same_rule_and_bcp_never_recommended():
    now = datetime(2026, 12, 1, 9)
    case = {"nid": "N1-000", "grade": "S", "deadline": (now + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}
    assert priority.compute(case, S(), now)["level"] == "추천"
    for g in ("B", "C", "P", "-"):
        assert priority.compute(case, S(grade=g), now)["level"] != "추천", g
    assert priority.compute(case, S(institution={**PUB, "basis": "name"}), now)["level"] == "검토"


def _findings(tmp_path):
    f = {"A1-000": {"grade": "-", "meta": {"bidNtceNm": "냉난방기 구입"}, "institution": PUB},
         "A2-000": {"grade": "C", "meta": {"bidNtceNm": "서버 구입"}, "institution": PUB},
         "A3-000": {"grade": "A", "meta": {"bidNtceNm": "규칙 후보"}},               # 규칙 후보는 선별 대상 아님
         "A4-000": {"grade": "-", "undecidable": "첨부 없음", "meta": {}},          # 판단 불가
         "PS-R1-000": {"grade": "-", "meta": {"bidNtceNm": "사전규격"}, "stage": "사전규격"},
         "A5-000": {"grade": "-", "meta": {"bidNtceNm": "탁자"}, "institution": PUB}}
    for v in f.values():
        v["direct_prod"] = ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"]
    fp = tmp_path / "f.json"
    fp.write_text(json.dumps(f, ensure_ascii=False))
    return fp


def test_apply_screen_promotes_without_judging_and_skips_ineligible(tmp_path, monkeypatch):
    fp = _findings(tmp_path)
    seen = []
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(cli, "_docs_from_cache", lambda nid, **k: [("규격서.hwp", "x")])
    monkeypatch.setattr("g2b.cases.local_deadline", lambda nid: "")
    monkeypatch.setattr(screen, "prefilter", lambda v, docs, *a: (v["meta"]["bidNtceNm"] != "탁자", ["후보"]))

    def fake_screen(nid, finding, docs, cands=None, cap=None, stats=None):
        seen.append(nid)
        ok = nid == "A1-000"
        return {"designated": ok, "item": "냉난방기", "brand": "엘지전자", "model": "", "file": "규격서.hwp",
                "quote": "엘지전자 제품으로 한다", "pass": ok, "cached": False}

    monkeypatch.setattr(screen, "screen", fake_screen)
    monkeypatch.setattr(llm_judge, "judge", lambda *a, **k: (_ for _ in ()).throw(AssertionError("판정은 다음 단계")))
    r = cli.apply_screen(fp, limit=300)
    assert r["status"] == "적용" and set(seen) == {"A1-000", "A2-000"}
    assert (r["eligible"], r["prefilter"], r["screened"], r["passed"]) == (3, 2, 2, 1)
    out = json.loads(fp.read_text())
    assert out["A1-000"]["grade"] == "S" and out["A1-000"]["screened"] and out["A1-000"]["confidence"] == "low"
    assert "llm" not in out["A1-000"] and out["A1-000"]["screen"]["brand"] == "엘지전자"
    assert out["A2-000"]["grade"] == "C" and out["A3-000"]["grade"] == "A"


def test_apply_screen_cap_budget_and_failure_isolation(tmp_path, monkeypatch):
    fp = _findings(tmp_path)
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(cli, "_docs_from_cache", lambda nid, **k: [("규격서.hwp", "x")])
    monkeypatch.setattr("g2b.cases.local_deadline", lambda nid: "")
    monkeypatch.setattr(screen, "prefilter", lambda v, docs, *a: (True, ["후보"]))

    def capped(nid, finding, docs, cands=None, cap=None, stats=None):
        stats["capped"] = 1
        return None

    monkeypatch.setattr(screen, "screen", capped)
    r = cli.apply_screen(fp, limit=0)
    assert r["skipped_cap"] == 3 and r["passed"] == 0
    r = cli.apply_screen(fp, deadline=0)  # 시간 예산 이미 지남
    assert r["skipped_budget"] == 3 and r["screened"] == 0

    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(screen, "screen", boom)
    r = cli.apply_screen(fp)
    assert r["failed"] == 3 and r["status"] == "적용"


def test_apply_screen_without_backend_is_not_applied(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_judge, "available", lambda: False)
    assert cli.apply_screen(_findings(tmp_path))["status"] == "미적용"


def test_cache_only_miss_does_not_consume_quota_or_wait_for_call_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(llm_judge, "CACHE", tmp_path)
    monkeypatch.setattr(llm_judge, "backend", lambda: "claude-cli")
    monkeypatch.setattr(screen, "_usage_ok", lambda *a: (_ for _ in ()).throw(AssertionError("호출 한도 차감")))
    monkeypatch.setattr(llm_judge, "_acquire_slot", lambda: (_ for _ in ()).throw(AssertionError("호출 슬롯 대기")))
    blocked = []
    saved = cli._block_llm_calls(blocked)
    try:
        assert screen._peek_or_charge("uncached", cap=0)
        raw, meta = llm_judge.call_structured("uncached", schema=screen.SCREEN_SCHEMA, system=screen.SCREEN_SYSTEM, model="test")
        assert raw is None and "캐시 전용" in meta["error"] and blocked == [1]
        assert not list(tmp_path.glob("*usage*.json"))
    finally:
        for name, original in saved.items():
            setattr(llm_judge, name, original)
    assert llm_judge.CACHE_ONLY is False


def test_step_screen_message(monkeypatch):
    monkeypatch.setattr(cli, "apply_screen", lambda **k: {"status": "적용", "reason": "", "eligible": 100, "prefilter": 20,
                                                          "screened": 20, "cached": 5, "called": 15, "passed": 2, "failed": 0})
    r = pipeline.step_screen(300)
    assert r["_message"].startswith("선별 20건 → 통과 2건") and r["_status"] == "성공"


def test_prefilter_skips_item_list_purchases():
    f = {"grade": "-", "meta": {"bidNtceNm": "2027년 수술 및 진료재료 구매(1군)"}, "institution": PUB}
    ok, why = screen.prefilter(f, [("품목표.xlsx", "모델: VANGUARD FEMORAL COMPONENT 183008 BIOMET")])
    assert not ok and "품목표" in why[0]


def test_screen_order_is_deadline_first(monkeypatch):
    dl = {"B-000": "2026-12-09 10:00:00", "A-000": "2026-12-20 10:00:00", "C-000": ""}
    monkeypatch.setattr("g2b.cases.local_deadline", lambda nid: dl[nid])
    monkeypatch.setattr("g2b.cases.parse_dt", lambda s: datetime.fromisoformat(s) if s else None)
    monkeypatch.setattr(cli, "_llm_order", lambda nid, v: (0 if dl[nid] else 1, 2, 0, nid))
    items = [(n, {"institution": PUB}) for n in ("A-000", "C-000", "B-000")]
    assert [n for n, _ in sorted(items, key=lambda x: cli._screen_order(*x))] == ["B-000", "A-000", "C-000"]


def test_screen_passes_when_quote_paraphrased_but_model_in_docs(monkeypatch):
    raw = json.dumps({"designated": True, "item": "양압지속유지기", "brand": "미기재", "model": "Airvo3 (PT301XX)",
                      "file": "규격서.pdf", "quote": "Airvo3 Optiflow 세트"})
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "call_structured", lambda *a, **k: (raw, {"seconds": 1}))
    monkeypatch.setattr(screen, "_peek_or_charge", lambda *a, **k: True)
    f = {"grade": "-", "meta": {"bidNtceNm": "의료장비 2종 구매"}}
    r = screen.screen("N", f, [("규격서.pdf", "9019.20-9000 _Airvo3 (Optiflow High Flow Humidifier System) Set 5")])
    assert r["pass"] and r["model_seen"] and not r["quote_verified"]
    r = screen.screen("N", f, [("규격서.pdf", "고유량 가습 산소 공급장치 5세트")])
    assert not r["pass"]


def test_screen_passes_model_only_spec_with_empty_brand(monkeypatch):
    """recall 표본 a(충주시 냉난방기): 인용은 검증됐지만 brand 가 빈칸(모델 번호만 기재)이라 탈락하던 것."""
    raw = json.dumps({"designated": True, "item": "히트펌프용실내기", "brand": "", "model": "AM110BN4DBH1",
                      "file": "내역서.xlsx", "quote": "냉방11.0/난방12.8kw\tAM110BN4DBH1\t대\t7"})
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "call_structured", lambda *a, **k: (raw, {"seconds": 1}))
    monkeypatch.setattr(screen, "_peek_or_charge", lambda *a, **k: True)
    f = {"grade": "-", "meta": {"bidNtceNm": "냉난방기 구매"}}
    r = screen.screen("N", f, [("내역서.xlsx", "히트펌프용실내기\t냉방11.0/난방12.8kw\tAM110BN4DBH1\t대\t7")])
    assert r["pass"] and r["quote_verified"] and r["model_seen"]
    # 모델 번호 같은 토큰이 없고 상표도 비면 여전히 탈락
    raw2 = json.dumps({"designated": True, "item": "냉난방기", "brand": "", "model": "벽걸이형",
                       "file": "내역서.xlsx", "quote": "벽걸이형 냉난방기"})
    monkeypatch.setattr(llm_judge, "call_structured", lambda *a, **k: (raw2, {"seconds": 1}))
    assert not screen.screen("N", f, [("내역서.xlsx", "벽걸이형 냉난방기 5대")])["pass"]


def test_llm_order_prefers_nearer_deadline_within_same_grade(monkeypatch):
    from datetime import datetime, timedelta

    from g2b import cases, cli

    now = datetime.now()
    dl = {"A-000": now + timedelta(days=10), "B-000": now + timedelta(days=1), "C-000": now - timedelta(days=1),
          "D-000": now + timedelta(days=20)}
    monkeypatch.setattr(cases, "local_deadline", lambda nid: dl[nid].strftime("%Y-%m-%d %H:%M"))
    v = {"grade": "A", "institution": {"public": True, "basis": "list"}}
    vm = {"grade": "M", "institution": {"public": True, "basis": "list"}}
    items = [("A-000", v), ("B-000", v), ("C-000", v), ("D-000", vm)]
    assert [n for n, x in sorted(items, key=lambda x: cli._llm_order(*x))] == ["B-000", "A-000", "D-000", "C-000"]
