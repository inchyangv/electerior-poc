"""직접생산 범위가 과거 결과·AI 경로·수동 명령에서 우회되지 않는지 검증한다."""
import json
from datetime import datetime

import pytest

from g2b import cases, cli, config, detect, letter, llm_judge, monitor, pipeline, priority, review, scope, send

DIRECT = "직접생산확인증명서[공기조화기(4010170901)]를 소지한 자만 참가할 수 있습니다."
SOURCE = "[국가-제한경쟁] 공고서.hwpx"


def finding(direct=True, **kw):
    return {"grade": "S", "meta": {"bidNtceNm": "공기조화기 구매"},
            "direct_prod": [f"[{SOURCE}] {DIRECT}"] if direct else [],
            "hits": [{"source": "시방서.hwp", "snippet": "LG ABC123 제품을 납품한다.", "models": ["ABC123"]}],
            "institution": {"public": True, "basis": "list"},
            "llm": {"ok": True, "agree": True, "n_votes": 2, "verdict": "위반 가능성 높음", "legit_reasons": []}, **kw}


@pytest.mark.parametrize("extra", [
    {}, {"grade": "T"}, {"grade": "A", "mfg_only": True},
    {"direct_prod": ["[공고서.pdf] 계약담당공무원은 직접생산 확인기준을 위반한 경우 계약을 해지할 수 있습니다."]},
    {"direct_prod": ["[공고서.pdf] 직접생산확인증명서는 제출하지 않아도 됩니다."]},
    {"direct_prod": ["[공고서.pdf] 중소기업자간 경쟁물품에 대한 계약이행능력심사 서류 제출"]},
    {"direct_prod": [f"[사전규격/공고서.pdf] {DIRECT}"]},
    {"grade": "M", "competition_items": []},
])
def test_general_brand_manufacturer_and_boilerplate_are_outside(extra):
    v = finding(False, **extra)
    assert not scope.included(v)
    for model in ("v1", "v2"):
        result = priority.compute({"deadline": "2099-01-01"}, v, model=model)
        assert result["scope_excluded"] and result["level"] != "추천"
    assert pipeline.select_candidates({"X-000": v})[0] == []


def test_direct_requirement_is_kept_and_quoted_for_screened_s_and_t():
    for grade in ("S", "T", "A"):
        v = finding(grade=grade)
        assert scope.direct_quotes(v) == [(SOURCE, DIRECT)]
        assert priority.compute({"deadline": "2099-01-01"}, v)["level"] == "추천"
        body = letter.build("X-000", v, local=False)
        assert "직접생산 확인을 요구" in body and DIRECT in body
        assert letter.LAW["direct"][0] in body
        assert SOURCE in letter.cited_sources(v)


def test_missing_requirement_is_review_only_even_with_high_llm():
    v = finding(False, grade="M", competition_items=["컴퓨터서버(4321150102)"])
    p = priority.compute({"deadline": "2099-01-01"}, v)
    assert scope.assess(v)["kind"] == "missing_requirement"
    assert p["level"] == "검토" and any("예외" in x for x in p["missing"])


def test_manual_registration_letter_approval_and_send_cannot_bypass_scope(tmp_path):
    v = finding(False)
    with cases.Store(tmp_path / "cases.db") as store:
        with pytest.raises(ValueError, match="직접생산.*범위"):
            cases.register(store, "X-000", v, actor="human")
        with pytest.raises(ValueError, match="직접생산.*범위"):
            letter.write_letters("X-000", v, out_root=tmp_path / "letters")
        assert not (tmp_path / "letters").exists()
        # 이전 버전에서 이미 등록·승인된 사건도 실제 발송 전에 막는다.
        store.create("X-000", v)
        store.transition("X-000", "검토대기", actor="old")
        with pytest.raises(cases.TransitionError, match="직접생산.*범위"):
            review.approve(store, "X-000", reviewer="human", findings={"X-000": v})
        store.approve("X-000", reviewer="old")
        cfg = config.Config(send=config.SendCfg(enabled=True))
        result = send.deliver(store, "X-000", cfg, object(), actor="human", finding=v)
        assert result["result"] == "refused" and "직접생산" in result["detail"]


def test_existing_cases_are_excluded_with_history_without_false_rejection(tmp_path):
    old, current = finding(False), finding()
    with cases.Store(tmp_path / "cases.db") as store:
        for nid, v in (("OLD-000", old), ("DIRECT-000", current)):
            store.create(nid, v)
            store.transition(nid, "검토대기", actor="old")
        store.approve("OLD-000", reviewer="old")
        store.mark_sent("OLD-000", actor="old", via="시험 기록")
        findings = {"OLD-000": old, "DIRECT-000": current}
        assert [r["case"]["nid"] for r in priority.rank(store, findings)] == ["DIRECT-000"]
        assert scope.reconcile(store, findings)["excluded"] == ["OLD-000"]
        assert [c["nid"] for c in store.list()] == ["DIRECT-000"]
        assert store.counts() == {"검토대기": 1}
        assert store.get("OLD-000")["status"] == "송부"
        assert store.history("OLD-000")[-1]["action"] == "탐지 범위 제외"
        assert len(store.list(include_excluded=True)) == 2
        assert monitor.rows(store) == []
        assert cases.verify(store, nids=["OLD-000"], remote=object()) == []
        assert not scope.reconcile(store, findings)["excluded"]


def test_stored_generic_results_are_not_sent_to_ai(tmp_path, monkeypatch):
    path = tmp_path / "findings.json"
    path.write_text(json.dumps({"RULE-000": finding(False, grade="T"), "SCREEN-000": finding(False, grade="-")}))
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(cli, "_docs_from_cache", lambda *a, **kw: pytest.fail("범위 밖 공고를 AI 입력으로 준비함"))
    assert cli.apply_llm(path)["judged"] == 0
    assert cli.apply_screen(path)["screened"] == 0
    assert cli.apply_v2(path)["done"] == 0


def test_sent_direct_production_case_remains_monitored_after_requirement_removed(tmp_path):
    with cases.Store(tmp_path / "cases.db") as store:
        cases.register(store, "DIRECT-000", finding(), actor="test", make_letter=False)
        store.approve("DIRECT-000", reviewer="test")
        store.mark_sent("DIRECT-000", actor="test", via="시험 기록")
        scope.reconcile(store, {"DIRECT-000": finding(False)})
        assert [r["nid"] for r in monitor.rows(store)] == ["DIRECT-000"]
        assert not store.get("DIRECT-000")["scope_excluded"]


def test_scope_stage_reclassifies_old_findings_without_rescanning(tmp_path, monkeypatch):
    path = tmp_path / "findings.json"
    path.write_text(json.dumps({"OLD-000": finding(False), "DIRECT-000": finding()}))
    monkeypatch.setattr(cases, "FINDINGS", path)
    result = pipeline.step_scope()
    saved = json.loads(path.read_text())
    assert result["included"] == 1
    assert saved["OLD-000"]["grade"] == "-" and saved["OLD-000"]["grade_outside_scope"] == "S"
    assert saved["DIRECT-000"]["grade"] == "S"


def test_penalty_sentence_is_not_a_direct_production_requirement():
    text = "계약담당공무원은 직접생산 확인기준을 위반한 경우 계약해지 조치를 할 수 있습니다."
    assert detect.find_direct_prod(text) == []
    assert detect.find_direct_prod(DIRECT)


def test_missing_requirement_monitor_detects_added_certificate_without_auto_closing():
    case = {"base_order": "000", "grade": "M", "evidence": [], "deadline": "2099-01-01"}
    rows = [{"order": "001", "kind": "변경공고"}]
    before = "구매 품목은 컴퓨터서버입니다. 납품 장소와 기한은 계약서에 따르며 검사 후 대금을 지급합니다. " * 3
    result = cases.assess(case, rows, before + DIRECT, before, now=datetime(2026, 12, 2))
    assert "직접생산 확인 요구 추가" in result["verdict"] and result["close"] is None
    unchanged = cases.assess(case, rows, before + "배송 일정만 변경합니다.", before)
    assert "직접생산 확인 요구 미확인" in unchanged["verdict"] and unchanged["close"] is None
