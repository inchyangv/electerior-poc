"""실제 공고의 선별 근거가 공문·붙임·시정 대조까지 이어지는 회귀 시험."""
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document

from g2b import cases as C
from g2b import cli, config, evidence, letter, monitor, pipeline, priority, report_html, review

NID = "TEST-DIRECT-000"
# 공개 사양서 문구를 바탕으로 한 가상 직접생산 공고. 실제 힌지 공고는 범위 밖이다.
QUOTE = "2) 납품물품: 삼화정밀 KKK-8300, 양쪽정지형"
DIRECT = "직접생산확인증명서를 소지한 자만 참가할 수 있습니다."
BEFORE = DIRECT + "\n" + QUOTE + "\n납품물품은 최상의 상품으로 납품되어야 하며 반드시 상기 제품으로 납품한다. 납품 장소는 수요기관이 지정하는 장소이다."
AFTER = "2) 납품물품: 양쪽정지형 플로어힌지\n동등 이상의 제품을 허용하며 객관적인 품질 및 성능 기준으로 검사한다. 납품 장소는 수요기관이 지정하는 장소이다."
SOURCE = "제품사양서 및 특기사항.txt"


def finding():
    return {"direct_prod": [f"[{SOURCE}] {DIRECT}"], "grade": "S", "screened": True, "hits": [], "evidence_hash": "same-document",
            "meta": {"bidNtceNm": "2026년 학교시설보수반 물품 구매(강화도어 힌지 3차)", "dminsttNm": "서울특별시교육청"},
            "institution": {"public": True, "basis": "list"},
            "screen": {"item": "플로어힌지", "brand": "삼화정밀", "model": "KKK-8300", "file": SOURCE,
                       "quote": QUOTE, "quote_verified": True},
            "llm": {"ok": True, "verdict": "위반 가능성 높음", "agree": True, "n_votes": 2, "legit_reasons": [],
                    "evidence_hash": "same-document", "quotes": [{"file": SOURCE, "text": QUOTE, "verified": "파일 일치"}]}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "config.toml")
    raw = tmp_path / "raw" / NID
    raw.mkdir(parents=True)
    (raw / SOURCE).write_text(BEFORE)
    for mod, name, value in [(letter, "OUT", tmp_path / "letters"), (letter, "RAW", raw.parent),
                             (letter, "DETAIL", tmp_path / "detail"), (letter, "NOTICES", tmp_path / "notices.jsonl"),
                             (C, "FINDINGS", tmp_path / "findings.json")]:
        monkeypatch.setattr(mod, name, value)
    monkeypatch.setattr(cli, "_docs_from_cache", lambda *a, **kw: [(SOURCE, BEFORE)])
    monkeypatch.setattr(C, "local_deadline", lambda nid: "20261203100000")
    C.FINDINGS.write_text(json.dumps({NID: finding()}, ensure_ascii=False))
    with C.Store(tmp_path / "cases.db") as store:
        yield store, tmp_path


class Remote:
    last_deadline = "20261210100000"

    def __init__(self, text=AFTER, order="001"):
        self.text, self.order, self.fetched = text, order, []

    def orders(self, biz):
        return [{"order": self.order, "kind": "변경공고"}]

    def fetch(self, biz, order):
        self.fetched.append(order)
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


def test_direct_production_screened_quote_to_letter_and_correction_history(env):
    store, root = env
    result = pipeline.step_register(store)
    assert result["_status"] == "성공" and len(result["new"]) == 1
    folder = root / "letters" / NID
    body = (folder / "letter_agency.md").read_text()
    assert QUOTE in body and SOURCE in body
    assert (folder / "attachments" / SOURCE).read_text() == BEFORE
    doc = Document(folder / "letter_agency.docx")
    assert "KKK-8300" in "\n".join(p.text for p in doc.paragraphs)
    assert store.get(NID)["evidence"] == ["KKK-8300"]
    again = pipeline.step_register(store)
    assert not again["new"] and not again["refreshed"]
    review.approve(store, NID, reviewer="tester", cfg=config.Config(), findings={NID: finding()})
    store.mark_sent(NID, actor="human:tester", via="문서24", note="시험용 저장소에서만 기록")
    remote = Remote()
    res = C.verify(store, remote=remote, now=datetime(2026, 12, 4))[0]
    assert res["verdict"].startswith("정정 추정") and res["diff"]["status"] == "문구 삭제"
    assert store.get(NID)["status"] == "확인중"
    assert store.get(NID)["deadline"] == remote.last_deadline
    assert store.get(NID)["latest_nid"].endswith("-001")
    store.reply(NID, actor="human:tester", note="동등품 허용으로 정정했다는 회신", reference="문서24 접수번호 123")
    items = monitor.rows(store)
    assert items[0]["reply_count"] == 1 and "원문 대조" in items[0]["action"]
    html = report_html.render("2026-12-04", [], monitoring=items)
    assert "시정 모니터링 1건" in html and "KKK-8300" in html and "동등품 허용" in html
    store.transition(NID, "종결", actor="human:tester", outcome="정정됨", reason="변경된 원문 확인")
    assert monitor.rows(store)[0]["status"] == "종결(정정됨)"


def test_old_draft_is_repaired_but_approved_draft_is_frozen(env):
    store, root = env
    C.register(store, NID, finding(), actor="test")
    folder = root / "letters" / NID
    (folder / "manifest.json").write_text("{}")
    store.set(NID, evidence="[]")
    assert pipeline.step_register(store)["refreshed"] == [NID]
    assert store.get(NID)["evidence"] == ["KKK-8300"]
    store.approve(NID, reviewer="tester")
    old = (folder / "letter_agency.md").read_bytes()
    changed = finding()
    changed["meta"]["bidNtceNm"] = "바뀐 제목"
    assert not C.refresh_pending(store, NID, changed)["refreshed"]
    assert (folder / "letter_agency.md").read_bytes() == old


def test_unverified_or_stale_ai_text_cannot_become_letter(env):
    store, root = env
    v = finding()
    v["screen"]["quote"] = "원문에는 전혀 없는 모델 강제 문장입니다."
    v["llm"]["quotes"][0]["text"] = v["screen"]["quote"]
    with pytest.raises(ValueError, match="원문 근거"):
        letter.write_letters(NID, v, cfg=config.Config())
    stale = finding()
    stale.pop("screen")
    stale["llm"]["evidence_hash"] = "old-document"
    assert evidence.quotes(stale) == []
    assert priority.compute({"deadline": "20990101100000"}, stale)["level"] == "검토"


def test_approval_fails_when_new_draft_cannot_be_written(env, monkeypatch):
    store, _ = env
    C.register(store, NID, finding(), actor="test")
    monkeypatch.setattr(letter, "write_letters", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(C.TransitionError, match="검토대기"):
        review.approve(store, NID, reviewer="tester", findings={NID: finding()})
    assert store.get(NID)["status"] == "검토대기"


def test_failed_initial_draft_is_retried_and_sender_changes_refresh_it(env, monkeypatch):
    store, root = env
    write = letter.write_letters
    monkeypatch.setattr(letter, "write_letters", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    result = pipeline.step_register(store)
    assert result["_status"] == "부분 실패" and result["draft_errors"]
    monkeypatch.setattr(letter, "write_letters", write)
    assert pipeline.step_register(store)["refreshed"] == [NID]
    assert store.get(NID)["note"] is None
    cfg = config.Config(sender=config.Sender(org="시험 발신 단체", name="시험 발신 단체 대표"))
    assert pipeline.step_register(store, cfg)["refreshed"] == [NID]
    assert "시험 발신 단체" in (root / "letters" / NID / "letter_agency.md").read_text()


def test_verify_records_failure_and_retries_without_using_old_text(env, monkeypatch):
    store, _ = env
    C.register(store, NID, finding(), actor="test")
    store.approve(NID, reviewer="tester")
    store.mark_sent(NID, actor="human:tester")
    monkeypatch.setattr(C, "local_text", lambda nid: AFTER)
    C.verify(store, remote=Remote(RuntimeError("첨부 수집 불완전")))
    c = store.get(NID)
    assert c["status"] == "송부" and c["check_error"]
    assert "불완전" in json.loads(store.checks(NID)[-1]["detail"])["error"]
    assert "오류" in monitor.rows(store)[0]["action"]
    C.verify(store, remote=Remote())
    assert store.get(NID)["check_error"] is None and len(store.checks(NID)) == 2


def test_same_order_change_and_extended_deadline_are_checked(env):
    store, _ = env
    C.register(store, NID, finding(), actor="test")
    r = C.verify(store, [NID], remote=Remote(order="000"), now=datetime(2026, 12, 4))[0]
    assert r["verdict"].startswith("정정 추정") and r["close"] is None
    assert store.get(NID)["status"] == "검토대기"
    assert store.get(NID)["deadline"] == "20261210100000"


def test_missing_baseline_and_older_search_result_do_not_claim_correction():
    case = {"base_order": "001", "evidence": ["KKK-8300"], "deadline": "20261101000000"}
    for row, prev in [({"order": "002", "kind": "변경공고"}, None), ({"order": "000", "kind": "등록공고"}, BEFORE)]:
        r = C.assess(case, [row], AFTER, prev)
        assert r["verdict"].startswith("확인불가") and r["close"] is None


def test_reply_is_not_correction_and_html_escapes_external_text(env):
    store, _ = env
    C.register(store, NID, finding(), actor="test")
    with pytest.raises(C.TransitionError):
        store.reply(NID, actor="tester", note="아직 안 보냄")
    store.approve(NID, reviewer="tester")
    store.mark_sent(NID, actor="human:tester")
    store.set(NID, sent_at="2026-11-01 10:00:00")
    assert monitor.rows(store, now=datetime(2026, 12, 1))[0]["reply_overdue"]
    store.reply(NID, actor="tester", note="<script>alert(1)</script> 회신")
    items = monitor.rows(store, now=datetime(2026, 12, 1))
    assert not items[0]["reply_overdue"] and store.get(NID)["status"] == "송부"
    html = report_html.render("2026-12-01", [], monitoring=items)
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_fresh_fetch_rejects_partial_download_even_if_old_cache_exists(tmp_path, monkeypatch):
    from g2b import browser

    monkeypatch.setattr(C, "RECHECK", tmp_path)
    monkeypatch.setattr(C, "local_text", lambda nid: AFTER)
    remote = object.__new__(C.Remote)
    remote.browser = browser
    remote._wait = lambda: None
    remote.g = SimpleNamespace(fetch_notice=lambda *a: {"attach_complete": False, "downloads": ["partial.zip"]})
    old = browser.RAW, browser.DETAIL
    with pytest.raises(RuntimeError, match="불완전"):
        remote.fetch("R26BK01856332", "001")
    assert (browser.RAW, browser.DETAIL) == old


def test_matching_quote_prefers_main_notice_over_prespec():
    v = finding()
    v["screen"]["file"] = "사전규격/" + SOURCE
    v["llm"]["quotes"][0]["file"] = "사전규격/" + SOURCE
    result = evidence.validate_ai(v, [("사전규격/" + SOURCE, BEFORE), (SOURCE, BEFORE)])
    assert result["screen"]["file"] == SOURCE and result["llm"]["quotes"][0]["file"] == SOURCE


def test_short_model_keeps_full_quote_for_monitoring():
    v = finding()
    v["screen"].update(brand="xTool", model="P3", quote="xTool P3 80W 레이저 각인기 본체 1대")
    assert evidence.keys(v) == ["xToolP380W레이저각인기본체1대"]


def test_probe_uses_screened_evidence_without_rule_hits(env):
    assert C._evidence_from_text(NID) == ["KKK-8300"]


def test_verified_screen_does_not_mask_invalid_judge_quotes():
    v = finding()
    v["llm"]["quotes"][0]["text"] = "존재하지 않는 인용으로 위반을 확정하면 안 됩니다."
    result = evidence.validate_ai(v, [(SOURCE, BEFORE)])
    assert not result["llm"]["ok"] and result["screen"]["quote_verified"]
    assert priority.compute({"deadline": "20990101100000"}, result)["level"] == "검토"


def test_older_cancellation_does_not_close_newer_case():
    result = C.assess({"base_order": "002"}, [{"order": "001", "kind": "취소공고"}])
    assert result["close"] is None and result["verdict"].startswith("확인불가")


def test_reply_due_is_preserved_from_written_letter(env):
    store, root = env
    cfg = config.Config(letter=config.LetterCfg(reply_days=7))
    C.register(store, NID, finding(), actor="test", cfg=cfg)
    due = json.loads((root / "letters" / NID / "manifest.json").read_text())["reply_due"]
    assert store.get(NID)["reply_due"] == due
    store.approve(NID, reviewer="tester")
    store.mark_sent(NID, actor="human:tester")
    assert monitor.rows(store, reply_days=30)[0]["reply_due"] == due


@pytest.mark.parametrize("problem", ["identity", "parse", "partial"])
def test_fresh_fetch_rejects_wrong_notice_or_unreadable_documents(tmp_path, monkeypatch, problem):
    from g2b import browser

    monkeypatch.setattr(C, "RECHECK", tmp_path)
    old_cache = tmp_path / "raw" / NID
    old_cache.mkdir(parents=True)
    (old_cache / "old.txt").write_text("이전 캐시를 성공 응답으로 사용하면 안 됨")

    def fetch(*a):
        browser.DETAIL.mkdir(parents=True)
        (browser.DETAIL / f"{NID}.json").write_text("{}")
        return {"attach_complete": True}

    monkeypatch.setattr(browser, "detail_identity", lambda d: ("wrong" if problem == "identity" else NID.rsplit("-", 1)[0], "000"))
    monkeypatch.setattr(cli, "_parse_folder", lambda *a: ([(SOURCE, BEFORE)],
                        {"errors": ["읽기 실패"] if problem == "parse" else [], "partial": ["OCR 누락"] if problem == "partial" else []}))
    remote = object.__new__(C.Remote)
    remote.browser, remote._wait, remote.g = browser, lambda: None, SimpleNamespace(fetch_notice=fetch)
    with pytest.raises(RuntimeError):
        remote.fetch(NID.rsplit("-", 1)[0], "000")
    assert (old_cache / "old.txt").exists()


def test_attachment_does_not_substitute_different_prespec_copy(tmp_path):
    import zipfile

    raw = tmp_path / "raw"
    raw.mkdir()
    for name, body in [("사전규격.zip", b"old text"), ("첨부.zip", b"current text")]:
        with zipfile.ZipFile(raw / name, "w") as z:
            z.writestr("spec.txt", body)
    dest = tmp_path / "attachments"
    atts = letter.collect_attachments("N-000", ["spec.txt", "사전규격/spec.txt"], dest, raw)
    assert all(a["saved"] for a in atts)
    assert (dest / "spec.txt").read_bytes() == b"current text"
    assert (dest / "사전규격_spec.txt").read_bytes() == b"old text"
