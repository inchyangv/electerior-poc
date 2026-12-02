"""K-1 상태 기계·승인 게이트, K-2 수정 확인 판정(네트워크 없음)."""
import json
import re
from datetime import datetime
from pathlib import Path

import pytest

from g2b import cases as C

FINDING = {
    "grade": "A",
    "meta": {"bidNtceNm": "냉난방기 구매", "dminsttNm": "○○시"},
    "hits": [{"brand": "LG", "matched": "LG", "models": ["32U701B"], "mandate": False, "snippet": "LG 32U701B"}],
}


@pytest.fixture
def store(tmp_path):
    s = C.Store(tmp_path / "cases.db")
    yield s
    s.close()


def new_case(store, nid="R26BK00000001-000"):
    store.create(nid, FINDING, actor="test")
    store.transition(nid, "검토대기", actor="test")
    return nid


def test_full_lifecycle_and_history(store):
    nid = new_case(store)
    store.approve(nid, reviewer="kim")
    store.mark_sent(nid, actor="human:kim", via="문서24")
    store.transition(nid, "확인중", actor="verify")
    store.transition(nid, "종결", actor="verify", outcome="정정됨")
    c = store.get(nid)
    assert c["status"] == "종결" and c["outcome"] == "정정됨" and C.label(c) == "종결(정정됨)"
    steps = [(h["from_status"], h["to_status"]) for h in store.history(nid)]
    assert steps == [(None, "탐지"), ("탐지", "검토대기"), ("검토대기", "승인"), ("승인", "송부"), ("송부", "확인중"), ("확인중", "종결")]


@pytest.mark.parametrize("frm_steps,to", [
    ([], "송부"), ([], "승인"), ([], "확인중"), ([], "종결"),
    (["검토대기"], "송부"), (["검토대기"], "확인중"), (["검토대기"], "종결"),
])
def test_disallowed_transitions_raise(store, frm_steps, to):
    nid = "R26BK00000002-000"
    store.create(nid, FINDING, actor="test")
    for s in frm_steps:
        store.transition(nid, s, actor="test")
    before = store.get(nid)["status"]
    with pytest.raises(C.TransitionError):
        store.transition(nid, to, actor="test", outcome="정정됨")
    assert store.get(nid)["status"] == before


def test_send_requires_human_approval(store):
    nid = new_case(store)
    # 검토대기에서 바로 송부 불가
    with pytest.raises(C.TransitionError):
        store.mark_sent(nid, actor="human:kim")
    # 자동 전이로는 승인·송부 불가
    for to in ("승인", "송부"):
        with pytest.raises(C.TransitionError):
            store.transition(nid, to, actor="pipeline")
    # 기각된 건은 송부 불가
    store.reject(nid, reviewer="kim", reason="오탐")
    with pytest.raises(C.TransitionError):
        store.mark_sent(nid, actor="human:kim")
    assert store.get(nid)["status"] == "기각"


def test_send_requires_review_approval_record(store):
    nid = new_case(store)
    # 승인 이력 없이 상태만 '승인'인 경우(직접 DB 조작)에도 송부 기록을 거부
    store.set(nid, status="승인")
    with pytest.raises(C.TransitionError):
        store.mark_sent(nid, actor="human:kim")


def test_close_requires_outcome_and_terminal_states(store):
    nid = new_case(store)
    store.approve(nid, reviewer="kim")
    store.mark_sent(nid, actor="human:kim")
    store.transition(nid, "확인중", actor="verify")
    with pytest.raises(C.TransitionError):
        store.transition(nid, "종결", actor="verify")  # 사유 없음
    with pytest.raises(C.TransitionError):
        store.transition(nid, "종결", actor="verify", outcome="그냥")
    store.transition(nid, "종결", actor="verify", outcome="미수정 마감")
    with pytest.raises(C.TransitionError):
        store.transition(nid, "확인중", actor="verify")


def test_reject_needs_reason_and_hold_keeps_status(store):
    nid = new_case(store)
    with pytest.raises(C.TransitionError):
        store.reject(nid, reviewer="kim", reason="")
    store.hold(nid, reviewer="kim", reason="원문 재확인")
    assert store.get(nid)["status"] == "검토대기"
    assert store.history(nid)[-1]["action"] == "보류"


def test_create_twice_raises(store):
    nid = new_case(store)
    with pytest.raises(C.TransitionError):
        store.create(nid, FINDING, actor="test")


def test_migrate_json_is_idempotent(store, tmp_path):
    old = {
        "R26BK01863166-000": {"grade": "T", "title": "냉난방기", "agency": "대구광역시 북구", "evidence": ["반드시LG에서개발된"],
                              "status": "미수정", "opened": "2026-11-30 02:04",
                              "history": [{"at": "2026-11-30 02:05", "rows": [{"order": "000", "kind": "등록공고"}], "verdict": "미수정"}],
                              "last_check": "2026-11-30 02:05"},
        "R26BK01744198-000": {"grade": "A", "title": "공기조화기", "agency": "진흥원", "evidence": ["E-8007"], "status": "초안",
                              "opened": "2026-11-30 03:02", "history": []},
    }
    p = tmp_path / "cases.json"
    p.write_text(json.dumps(old, ensure_ascii=False))
    r = C.migrate_json(store, p)
    assert sorted(r["moved"]) == sorted(old)
    assert C.migrate_json(store, p)["moved"] == []
    c = store.get("R26BK01863166-000")
    assert c["status"] == "검토대기" and c["evidence"] == ["반드시LG에서개발된"]
    assert len(store.checks("R26BK01863166-000")) == 1
    assert store.get("R26BK01744198-000")["status"] == "검토대기"


# ---------------------------------------------------------------- K-2 판정(순수 함수)

CASE = {"evidence": ["반드시LG에서개발된분지관세트를사용해", "32U701B"], "base_order": "000", "deadline": "2026-12-08 10:00:00"}
BEFORE = "배관은 구부러지는 부분을 적게 한다. 반드시 LG에서 개발된 분지관 세트를 사용해야 한다. 모니터 LG 32U701B 1대. 끝. 납품 장소는 수요기관이 지정하는 곳으로 하며 기타 사항은 공고서와 시방서에 따른다."
AFTER = "배관은 구부러지는 부분을 적게 한다. 동등 이상 성능의 분지관 세트를 사용해야 한다. 모니터 32형 UHD 1대. 끝. 납품 장소는 수요기관이 지정하는 곳으로 하며 기타 사항은 공고서와 시방서에 따른다."
EARLY = datetime(2026, 12, 1)
LATE = datetime(2026, 12, 9)


def test_assess_unchanged_before_and_after_deadline():
    rows = [{"order": "000", "kind": "등록공고"}]
    assert C.assess(CASE, rows, now=EARLY)["verdict"] == "미수정"
    assert C.assess(CASE, rows, now=EARLY)["close"] is None
    r = C.assess(CASE, rows, now=LATE)
    assert r["verdict"] == "미수정 마감" and r["close"] == "미수정 마감"


def test_assess_cancelled():
    r = C.assess(CASE, [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "취소공고"}], now=EARLY)
    assert r["verdict"] == "취소됨" and r["close"] == "취소됨"


def test_assess_revision_removed_phrase_with_diff():
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    r = C.assess(CASE, rows, AFTER, BEFORE, now=EARLY)
    # 문구가 빠져도 자동 종결하지 않는다(감사 19) — '정정 추정'으로 두고 사람이 cases close 로 종결
    assert r["verdict"].startswith("정정 추정") and r["close"] is None
    d = r["diff"]
    assert d["status"] == "문구 삭제"
    first = d["evidence"][0]
    assert first["before"] and not first["after"]
    assert "동등 이상 성능의" in (first["replaced_with"] or "")
    assert any("동등" in x for x in C.format_diff(d))


def test_assess_revision_kept_phrase_closes_after_deadline():
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    kept = BEFORE.replace("1대", "2대")
    r = C.assess(CASE, rows, kept, BEFORE, now=EARLY)
    assert r["verdict"] == "정정됨(문구 유지)" and r["close"] is None and r["diff"]["status"] == "문구 유지"
    # 새 차수 마감일이 연장되면 그 날짜를 따른다
    r = C.assess(CASE, rows, kept, BEFORE, now=LATE, deadline="2026-12-20 10:00")
    assert r["close"] is None
    r = C.assess(CASE, rows, kept, BEFORE, now=LATE)
    # 정정공고가 있었으면 문구가 남아도 자동 '미수정 마감' 하지 않는다(사람 확인)
    assert r["verdict"].startswith("정정됨(문구 유지) — 마감 지남") and r["close"] is None


def test_assess_no_rows_or_text():
    assert C.assess(CASE, [], now=LATE)["verdict"] == "확인불가"
    assert C.assess(CASE, [{"order": "001", "kind": "변경공고"}], None, None, now=EARLY)["verdict"].startswith("확인불가")


def test_parse_dt_formats():
    assert C.parse_dt("2026-10-14 10:00:00") == datetime(2026, 10, 14, 10, 0)
    assert C.parse_dt("2026/10/14 10:00") == datetime(2026, 10, 14, 10, 0)
    assert C.parse_dt("20261014") == datetime(2026, 10, 14)
    assert C.parse_dt("") is None


class FakeRemote:
    def __init__(self, rows, text=None):
        self.rows, self.text, self.fetched = rows, text, []

    def orders(self, biz_no):
        return self.rows

    def fetch(self, biz_no, order):
        self.fetched.append((biz_no, order))
        return self.text

    def close(self):
        pass


def test_verify_moves_sent_case_and_only_records_unsent(store, monkeypatch):
    monkeypatch.setattr(C, "local_text", lambda nid: BEFORE if nid.endswith("-000") else None)
    monkeypatch.setattr(C, "local_deadline", lambda nid: "")
    sent = new_case(store, "R26BK00000010-000")
    store.approve(sent, reviewer="kim")
    store.mark_sent(sent, actor="human:kim")
    pending = new_case(store, "R26BK00000011-000")
    remote = FakeRemote([{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}], AFTER)
    res = C.verify(store, [sent, pending], remote=remote, now=EARLY)
    assert all(r["verdict"].startswith("정정 추정") for r in res)
    assert store.get(sent)["status"] == "확인중"  # 자동 종결 안 함 — 사람이 cases close 로
    assert store.get(pending)["status"] == "검토대기"  # 송부 전 사건은 기록만
    assert len(store.checks(pending)) == 1


def test_verify_default_targets_only_active(store):
    new_case(store)
    assert C.verify(store, remote=FakeRemote([])) == []


# ---------------------------------------------------------------- 전송 코드 위치·승인 경로(정적 검사)

G2B = Path(C.__file__).parent


def test_outbound_code_only_in_send_module():
    """전송 라이브러리는 g2b/send.py 에만 있다(그 밖의 모듈은 보내지 않는다)."""
    banned = re.compile(r"\bsmtplib\b|\bsendmail\b|imaplib|twilio|requests\.post|urllib\.request\.urlopen\(.*data=|send_?fax", re.I)
    for p in G2B.glob("*.py"):
        if p.name in ("send.py", "browser.py", "llm_judge.py"):  # 발송 전용 / 공개 화면 조회 / LLM 호출
            continue
        assert not banned.search(p.read_text()), f"{p.name} 에 외부 송부로 보이는 코드"


def test_only_send_module_approves_automatically():
    for name in ("pipeline.py", "cli.py", "letter.py", "review.py"):
        src = (G2B / name).read_text()
        assert ".auto_approve(" not in src and "mark_sent(" not in src, name
    assert "auto_approve(" in (G2B / "send.py").read_text()


def test_auto_policy_approval_allows_send_and_is_distinguishable(store):
    nid = new_case(store)
    store.auto_approve(nid, reason="정책")
    assert store.approved_by(nid) == C.AUTO_ACTOR
    store.mark_sent(nid, actor=C.AUTO_ACTOR, via="email:a@b.kr")
    actors = [(h["to_status"], h["actor"]) for h in store.history(nid)]
    assert ("승인", "auto-policy") in actors and ("송부", "auto-policy") in actors
    assert not any(a.startswith("review:") for _, a in actors)


def test_review_approve_allocates_docno_and_rejects_non_pending(store, monkeypatch):
    from g2b import config, review

    cfg = config.Config(letter=config.LetterCfg(docno_format="{prefix}-{year}-{seq:03d}", docno_prefix="가"))
    a, b = new_case(store, "R26BK00000020-000"), new_case(store, "R26BK00000021-000")
    from g2b import letter
    monkeypatch.setattr(letter, "write_letters", lambda *a, **kw: {"dir": str(store.path.parent)})
    current = {n: {**FINDING, "direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"]} for n in (a, b)}
    ca = review.approve(store, a, reviewer="kim", cfg=cfg, findings=current)
    cb = review.approve(store, b, reviewer="kim", cfg=cfg, findings=current)
    year = datetime.now().year
    assert ca["status"] == "승인" and ca["docno"] == f"가-{year}-001" and cb["docno"] == f"가-{year}-002"
    with pytest.raises(C.TransitionError):
        review.approve(store, a, reviewer="kim", cfg=cfg, findings={})  # 이미 승인
    assert store.history(a)[-1]["actor"] == "review:kim"


def test_assess_without_evidence_does_not_close():
    rows = [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}]
    r = C.assess({**CASE, "evidence": []}, rows, AFTER, BEFORE, now=EARLY)
    assert r["verdict"] == "정정됨(대조 문구 없음)" and r["close"] is None


# ---------------------------------------------------------------- 실제 정정공고 쌍(회귀 고정, 발췌)

REV = Path(__file__).parent / "fixtures" / "revisions"
PAIRS = json.loads((REV / "pairs.json").read_text()) if (REV / "pairs.json").exists() else {}


def _pair(biz):
    return (REV / f"{biz}-000.txt").read_text(), (REV / f"{biz}-001.txt").read_text()


def test_real_pair_qualification_relaxed_ignores_moved_block_and_spacing():
    prev, new = _pair("R26BK01865085")
    d = C.diff_summary(prev, new, [])
    assert d["moved_lines"] >= 6  # 압축 파일 안 순서만 바뀐 블록은 차이로 세지 않는다
    joined = " ".join(c["before"] for c in d["changes"])
    assert "연속 1년 이상 주․부식 납품업체로서, 100인 이상" in joined
    assert not any("1년 이내" in c["after"] for c in d["changes"])  # '1년이내'→'1년 이내' 띄어쓰기만 바뀐 것은 제외
    cls = C.classify_change({}, {}, d)
    assert cls["categories"] == ["참가자격"]


def test_real_pair_spec_sheet_added():
    prev, new = _pair("R26BK01864924")
    d = C.diff_summary(prev, new, [])
    assert d["removed_lines"] == 0 and any("제 품 사 양" in c["after"] for c in d["changes"])
    meta = PAIRS["R26BK01864924"]
    files = lambda xs: {"_files": [{"orgnlAtchFileNm": x} for x in xs], "dmItemMap": {"x": 1}}  # noqa: E731
    cls = C.classify_change(files(meta["files_000"]), files(meta["files_001"]), d)
    assert cls["categories"][:2] == ["첨부 추가", "규격(본문)"] and cls["files_added"] == ["제품사양서.hwpx"]


def test_real_pair_assess_without_evidence_does_not_close():
    prev, new = _pair("R26BK01865085")
    r = C.assess({"evidence": [], "base_order": "000"}, [{"order": "000", "kind": "등록공고"}, {"order": "001", "kind": "변경공고"}],
                 new, prev, now=EARLY)
    assert r["verdict"] == "정정됨(대조 문구 없음)" and r["close"] is None


def test_classify_change_detail_fields():
    pd = {"dmItemMap": {"slprRcptDdlnDt": "2026-12-01 10:00", "prspPrce": 100, "intpLmtCn": "A"},
          "dmItemItemList": [{"dtlsPrnmNo": "1", "prchsDtlItemQty": 1}]}
    nd = {"dmItemMap": {"slprRcptDdlnDt": "2026-12-08 10:00", "prspPrce": 120, "intpLmtCn": "B"},
          "dmItemItemList": [{"dtlsPrnmNo": "1", "prchsDtlItemQty": 2}]}
    cls = C.classify_change(pd, nd, {"changes": [], "same": True})
    assert cls["categories"][:4] == ["일정", "금액", "참가자격", "품목·수량"]
    assert cls["fields"]["slprRcptDdlnDt"] == ("2026-12-01 10:00", "2026-12-08 10:00")
    assert "첨부 본문 같음" in cls["categories"]
