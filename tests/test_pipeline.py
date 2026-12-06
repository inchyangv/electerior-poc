"""R-1 일일 파이프라인: 단계 격리, 잠금, 중복 없는 재실행, 승인·송부 없음."""
import argparse
import json

import pytest

from g2b import cases as C
from g2b import config, grades, letter, pipeline


def F(grade, inst=None, name="공고"):
    v = {"grade": grade, "meta": {"bidNtceNm": name, "dminsttNm": "○○시"}, "direct_prod": [] if grade == "M" else ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "mfg_only": False,
         "competition_items": ["컴퓨터서버(4321150102)"] if grade == "M" else [], "hits": [{"brand": "LG", "matched": "LG", "models": ["ABC123"], "mandate": True,
                                            "equiv": False, "compat": False, "snippet": "반드시 LG ABC123", "source": "규격서.hwp"}],
         "parse_errors": []}
    if inst is not None:
        v["institution"] = inst
    return v


FINDINGS = {
    "R26BK00000001-000": F("A"),
    "R26BK00000002-000": F("T"),
    "R26BK00000003-000": F("M", {"public": True, "regime": "지방", "kind": "지자체", "reason": ""}),
    "R26BK00000004-000": F("M", {"public": False, "regime": "기타", "kind": "사립대", "reason": "산학협력단"}),
    "R26BK00000005-000": F("M"),            # 기관 판정 없음
    "R26BK00000006-000": F("P"),
    "R26BK00000007-000": F("Z"),            # 모르는 등급
    "R26BK00000008-000": F("B"),
    "R26BK00000001-001": F("A"),            # 같은 공고의 다음 차수 — 중복 등록 안 함
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    fp = tmp_path / "findings.json"
    fp.write_text(json.dumps(FINDINGS, ensure_ascii=False))
    monkeypatch.setattr(C, "FINDINGS", fp)
    monkeypatch.setattr(C, "DETAIL", tmp_path / "detail")
    monkeypatch.setattr(letter, "OUT", tmp_path / "letters")
    monkeypatch.setattr(letter, "RAW", tmp_path / "raw")
    monkeypatch.setattr(letter, "DETAIL", tmp_path / "detail")
    monkeypatch.setattr(letter, "NOTICES", tmp_path / "notices.jsonl")
    monkeypatch.setattr(config, "DEFAULT_PATH", tmp_path / "config.toml")
    from g2b import ops

    monkeypatch.setattr(ops, "STATE", tmp_path / "run_state.json")
    monkeypatch.setattr(ops, "HISTORY", tmp_path / "run_history.jsonl")
    monkeypatch.setattr(ops, "LOGS", tmp_path / "logs")
    from g2b import send

    monkeypatch.setattr(send, "latest_version", lambda c, **k: {"ok": True, "latest": c.get("base_order") or "000", "kind": "등록공고"})
    return tmp_path


def args(tmp, **kw):
    a = dict(since="1d", no_collect=True, no_scan=True, no_llm=True, no_verify=False,
             out=str(tmp / "daily"), db=str(tmp / "cases.db"), lock=str(tmp / "run.lock"),
             history=str(tmp / "run_history.jsonl"))
    a.update(kw)
    return argparse.Namespace(**a)


def test_select_candidates():
    reg, skipped = pipeline.select_candidates(FINDINGS)
    assert set(reg) == {"R26BK00000001-000", "R26BK00000002-000", "R26BK00000003-000", "R26BK00000001-001"}
    why = {x["nid"]: x["reason"] for x in skipped}
    assert "사립대" in why["R26BK00000004-000"] or "False" in why["R26BK00000004-000"]
    assert "미적용" in why["R26BK00000005-000"]
    assert "R26BK00000006-000" in why and "R26BK00000007-000" in why


def test_unknown_grade_does_not_crash():
    assert grades.order("Z") == len(grades.ORDER) - 1
    assert "Z" in grades.all_seen(["A", "Z"]) and grades.desc("Z")


def test_run_registers_pending_only_and_is_idempotent(env):
    last = pipeline.run(args(env))
    assert last["failed"] == []
    s = C.Store(env / "cases.db")
    rows = {c["nid"]: c for c in s.list()}
    assert set(rows) == {"R26BK00000001-000", "R26BK00000002-000", "R26BK00000003-000"}
    assert all(c["status"] == "검토대기" for c in rows.values())
    assert (env / "letters" / "R26BK00000001-000" / "letter_agency.md").exists()
    assert (env / "letters" / "R26BK00000001-000" / "review.md").exists()
    # 재실행: 중복 없음
    pipeline.run(args(env))
    assert len(s.list()) == 3
    # 어떤 이력에도 승인·송부가 없다
    for nid in rows:
        assert all(h["to_status"] not in ("승인", "송부") for h in s.history(nid))
    s.close()
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert "검토대기 3건" in md and "미적용" not in md.split("## 단계")[0]
    assert json.loads((env / "daily" / "last_run.json").read_text())["pending"] == 3


def test_step_failure_is_isolated(env, monkeypatch):
    def boom():
        raise RuntimeError("탐지 고장")

    monkeypatch.setattr(pipeline, "step_scan", boom)
    monkeypatch.setattr(pipeline, "step_collect", lambda *a: {"_status": "미적용", "_message": "browser.collect() 없음"})
    last = pipeline.run(args(env, no_scan=False, no_collect=False))
    st = {s["name"]: s["status"] for s in last["steps"]}
    assert st["탐지"] == "실패" and st["수집"] == "미적용" and st["등록"] == "성공"
    assert last["failed"] == ["탐지"]
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert "탐지 고장" in md and "미적용 단계" in md


def test_html_failure_does_not_publish_old_report_as_current(env, monkeypatch):
    from datetime import date
    from g2b import report_html

    (env / "daily").mkdir()
    (env / "daily" / f"{date.today()}.html").write_text("이전 보고")
    monkeypatch.setattr(report_html, "render", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("HTML 생성 실패")))
    last = pipeline.run(args(env))
    assert "HTML 보고" in last["failed"] and last["report_html"] == ""
    progress = json.loads((env / "daily/current_run.json").read_text())
    assert progress["state"] == "attention" and progress["run_id"] == last["run_id"]


def test_lock_prevents_concurrent_run(env):
    with pipeline.run_lock(env / "run.lock"):
        with pytest.raises(pipeline.Locked):
            pipeline.run(args(env))


def test_stale_lock_file_from_dead_process_does_not_block(env):
    # 잠금은 flock(커널이 프로세스 종료 때 푼다) — 죽은 pid 가 적힌 파일이 남아 있어도 다음 실행은 잡고 자기 pid 로 덮어쓴다
    import os

    lock = env / "run.lock"
    lock.write_text("pid=999999 started=2026-11-30 21:43:58\n")
    with pipeline.run_lock(lock):
        assert lock.read_text().startswith(f"pid={os.getpid()} ")


def test_parse_since():
    assert pipeline.parse_since("1d") == 1 and pipeline.parse_since("3") == 3 and pipeline.parse_since(None) is None
    with pytest.raises(argparse.ArgumentTypeError):
        pipeline.parse_since("yesterday")


def test_verify_step_uses_only_active_cases(env, monkeypatch):
    called = []
    monkeypatch.setattr(C, "verify", lambda store, **kw: called.append(1) or [])
    pipeline.run(args(env))
    assert called == []  # 송부된 사건이 없으면 나라장터에 접속하지 않는다


def test_default_run_verifies_sent_cases_and_respects_opt_out(env, monkeypatch):
    called = []
    nid = "R26BK00000001-000"
    with C.Store(env / "cases.db") as s:
        C.register(s, nid, FINDINGS[nid], actor="test")
        s.approve(nid, reviewer="tester")
        s.mark_sent(nid, actor="human:tester")
    monkeypatch.setattr(C, "verify", lambda store, nids, **kw: called.append((nids, kw["limit"])) or [])
    pipeline.run(args(env))
    assert called == [([nid], 20)]
    pipeline.run(args(env, no_verify=True))
    assert len(called) == 1


def test_attach_status_and_undecidable():
    from g2b import cli

    st, note, kind = cli.attach_status({"fetch": {"kind": "표준", "attach_state": "받지 못함", "attach_note": "x"}}, {})
    assert (st, kind) == ("받지 못함", "표준") and cli.undecidable(st, kind, note)
    assert cli.undecidable("받음", "연계기관(첨부 없음)", "").startswith("연계기관")
    assert cli.undecidable("받음", "표준", "") == "" and cli.undecidable("원래 없음", "표준", "") == ""
    # 예전 행(attach_state 없음)은 browser.classify_attach 로 분류
    st, _, kind = cli.attach_status({"fetch": {"files": 2, "downloads": ["첨부1.zip"], "error": ""}}, {"dmItemMap": {"a": 1}})
    assert kind == "표준" and st in ("받음", "")


def test_outside_attachment_source_is_labelled(tmp_path):
    from g2b import cli

    (tmp_path / "사전규격1.zip").write_bytes(b"")  # 깨진 zip이어도 출처 이름은 붙는다
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("규격서.txt", "삼성 모니터")
    (tmp_path / "사전규격1.zip").write_bytes(buf.getvalue())
    docs, _ = cli._scan_folder(tmp_path, tmp_path / "text")
    assert ("사전규격/규격서.txt", "삼성 모니터") in docs
    assert letter.source_note("사전규격/규격서.txt").startswith(" ※ 사전규격")
    assert letter.source_note("시방서.hwp") == ""


def test_scan_passes_agency_and_stores_confidence(tmp_path, monkeypatch):
    from g2b import cli, detect

    for name, sub in (("DATA", "data"), ("TEXT", "text"), ("PARSE_CACHE", "pc")):
        monkeypatch.setattr(cli, name, tmp_path / sub)
    (tmp_path / "data").mkdir()
    folder = tmp_path / "raw" / "R26BK00000099-000"
    folder.mkdir(parents=True)
    (folder / "규격서.txt").write_text("직접생산확인증명서 소지 업체. 규격: 삼성전자 LH55QMCEBGCXKR 55인치 10대")
    seen = {}
    real = detect.analyze

    def spy(docs, title="", agency=""):
        seen["agency"] = agency
        return real(docs, title=title, agency=agency)

    monkeypatch.setattr(detect, "analyze", spy)
    meta = {"bidNtceNm": "모니터 구매", "dminsttNm": "○○시청", "fetch": {"attach_state": "받음", "kind": "표준"}}
    cli._scan([folder], {"R26BK00000099-000": meta}, "t")
    f = json.loads((tmp_path / "data" / "findings_t.json").read_text())["R26BK00000099-000"]
    assert seen["agency"] == "○○시청"
    for k in ("confidence", "confidence_score", "reasons", "counter_signals", "doc_types"):
        assert k in f
    assert f["confidence"] in ("high", "medium", "low") and f["doc_types"]
    assert "신뢰도" in (tmp_path / "data" / "report_t.md").read_text()


def test_review_and_summary_show_confidence(env):
    from g2b import review

    v = {**F("A"), "confidence": "medium", "confidence_score": 0.55, "reasons": ["모델 지정"],
         "counter_signals": ["여러 제조사 열거"]}
    text = "\n".join(review.describe({"nid": "X-000", "grade": "A", "status": "검토대기", "title": "t", "agency": "a",
                                      "outcome": None}, v))
    assert "탐지 신뢰도: medium (0.55)" in text and "반대 신호: 여러 제조사 열거" in text
    fp = env / "findings.json"
    data = json.loads(fp.read_text())
    data["R26BK00000001-000"].update(confidence="high", confidence_score=0.9, counter_signals=["예시 표기"])
    fp.write_text(json.dumps(data, ensure_ascii=False))
    last = pipeline.run(args(env, no_verify=True))
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert "탐지 신뢰도: high (0.90)" in md and "반대 신호: 예시 표기" in md


# ---------------------------------------------------------------- 운영 감시(ops)

from datetime import date  # noqa: E402

from g2b import ops  # noqa: E402

OK = {"searched": 120, "new": 20, "failed": 1, "pending": 0, "attach_state": {"받음": 15, "받지 못함": 5},
      "kinds": {"표준": 18, "다수공급자": 2}}


def test_assess_collect_signals():
    hist = [{"searched": 100, "attach_miss_rate": 0.2}] * 5
    assert ops.assess_collect(OK, hist, status="성공", weekday=1) == []
    assert any("0건" in a for a in ops.assess_collect({**OK, "searched": 0}, hist, status="성공", weekday=1))
    assert ops.assess_collect({**OK, "searched": 0, "candidates": 0}, hist, status="성공", weekday=6) == []  # 일요일 0건은 정상
    assert any("급감" in a for a in ops.assess_collect({**OK, "searched": 10}, hist, status="성공", weekday=1))
    assert any("실패율" in a for a in ops.assess_collect({**OK, "new": 5, "failed": 5}, hist, status="성공", weekday=1))
    assert any("받지 못함" in a for a in ops.assess_collect({**OK, "attach_state": {"받음": 2, "받지 못함": 8}}, hist,
                                                         status="성공", weekday=1))
    assert any("형식 변화" in a for a in ops.assess_collect({**OK, "kinds": {"기타(newDtl.do)": 15, "표준": 5}}, hist,
                                                         status="성공", weekday=1))
    assert ops.assess_collect(None, hist, status="실패") == ["수집 단계 실패 — 로그 확인"]
    assert ops.assess_collect(None, hist, status="건너뜀") == []
    budget = {"new": 3, "failed": 0, "pending": None, "searched": None, "budget_hit": True}
    assert ops.assess_collect(budget, hist, status="성공", weekday=1) == []  # 예산 중단은 이상 아님


def test_backlog_window_and_resume():
    st = {}
    assert ops.collect_window(st, 1, 7, date(2026, 12, 2)) == 1
    st = ops.update_backlog(st, window_days=1, complete=False, today=date(2026, 12, 2))
    assert st["collect"]["backlog_since"] == "2026-12-02"
    assert ops.collect_window(st, 1, 7, date(2026, 12, 4)) == 3  # 12/2 부터 다시
    assert ops.collect_window(st, 1, 2, date(2026, 12, 9)) == 2  # 상한
    st = ops.update_backlog(st, window_days=3, complete=True, today=date(2026, 12, 4))
    assert "backlog_since" not in st["collect"] and ops.collect_window(st, 1, 7, date(2026, 12, 5)) == 1


def test_step_collect_limit_budget_and_state(env):
    from g2b import config as cfgmod

    calls = []

    def fake(since_days=None, limit=None, log=print):
        calls.append((since_days, limit))
        return {**OK, "pending": 7}

    rc = cfgmod.RunCfg(max_new=20, time_budget_min=60)
    r = pipeline.step_collect(1, rc, fake, [])
    assert calls == [(1, 20)] and "다음 실행이 이어받음" in r["_message"]
    assert ops.load_state()["collect"]["backlog_since"]

    def slow(since_days=None, limit=None, log=print):
        log("공고 하나 받음")
        raise AssertionError("시간 예산을 넘었는데 계속 진행")

    r = pipeline.step_collect(1, cfgmod.RunCfg(time_budget_min=-1), slow, [])
    assert r["budget_hit"] and "시간 예산" in r["_message"]


def test_prune_logs_only_old_run_logs(tmp_path):
    import os
    import time

    d = tmp_path / "logs"
    d.mkdir()
    old, new, other = d / "run-2026-01-01.log", d / "run-2026-12-01.log", d / "launchd.out.log"
    for p in (old, new, other):
        p.write_text("x")
    t = time.time() - 40 * 86400
    os.utime(old, (t, t))
    os.utime(other, (t, t))
    assert ops.prune_logs(30, d) == ["run-2026-01-01.log"]
    assert new.exists() and other.exists() and not old.exists()


def test_consecutive_failures():
    h = [{"failed": []}, {"failed": ["수집"]}, {"failed": [], "collect_alerts": ["0건"]}]
    assert ops.consecutive_failures(h) == 2
    assert ops.consecutive_failures(h + [{"failed": []}]) == 0


def test_run_reports_collect_alert_and_stale_pending(env):
    def zero(since_days=None, limit=None, log=print):
        return {"searched": 0, "candidates": 0, "new": 0, "failed": 0, "pending": 0}

    first = pipeline.run(args(env))  # 사건 등록
    data = json.loads((env / "findings.json").read_text())
    data["R26BK00000002-000"]["grade"] = "-"
    (env / "findings.json").write_text(json.dumps(data, ensure_ascii=False))
    a = args(env, no_collect=False, collect_fn=zero)
    import g2b.ops as O

    real_assess = O.assess_collect
    O.assess_collect = lambda r, h, **kw: real_assess(r, h, **{**kw, "weekday": 1})
    try:
        last = pipeline.run(a)
    finally:
        O.assess_collect = real_assess
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert "수집 이상" in md and any("0건" in x for x in last["collect_alerts"])
    assert "지금은 후보가 아닌 사건" in md and "R26BK00000002-000" in md
    assert first["consecutive_failures"] == 0 and last["consecutive_failures"] >= 1


def test_doctor_runs_without_network(env, monkeypatch, capsys):
    from g2b import doctor

    monkeypatch.setattr(doctor, "check_tools", lambda r: r.add(doctor.OK, "도구: 가짜", "생략"))
    monkeypatch.setattr(doctor, "check_launchd", lambda r: r.add(doctor.WARN, "자동 실행: 등록", "생략"))
    monkeypatch.setattr(doctor, "DATA", env)
    code = doctor.main([])
    out = capsys.readouterr().out
    assert "[설정]" in out and "[디스크]" in out and code in (0, 1)


def test_grade_s_is_registered_and_lettered(env):
    from g2b import grades

    assert grades.ORDER[:3] == ["A", "T", "S"] and "S" in grades.AUTO_CASE and "S" in grades.LETTER
    assert "S" in letter.TYPE_BY_GRADE and letter.TYPE_BY_GRADE["S"][1] == ["brand"]
    reg, _ = pipeline.select_candidates({"R26BK00000077-000": F("S")})
    assert reg == ["R26BK00000077-000"]
    t = letter.build("R26BK00000077-000", F("S"), cfg=config.Config(), local=True)
    assert letter.LAW["brand_local"][0] in t and "특정 상표·모델" in t


# ---------------------------------------------------------------- 요약 메일·stale 기각·사전규격


def test_run_sends_digest_and_redirect_copies(env):
    from g2b import send

    sent = []

    class T:
        def send(self, msg):
            sent.append(msg)

    c = config.Config(send=config.SendCfg(enabled=True, redirect_to="me@example.net", mail_from="x@resend.dev"),
                      run=config.RunCfg(send=True))
    import os

    os.environ["RESEND_API_KEY"] = "re_test_only"
    try:
        last = pipeline.run(args(env, no_verify=True, send_cfg=c, transport_factory=lambda cfg: T()))
    finally:
        os.environ.pop("RESEND_API_KEY", None)
    kinds = [m.get("X-G2B-Kind") for m in sent]
    assert kinds.count("digest") == 1 and all(m["To"] == "me@example.net" for m in sent)
    dg = next(m for m in sent if m.get("X-G2B-Kind") == "digest")
    assert dg["Subject"].startswith(f"[나라장터 점검] {last['day']} 후보 3건 · 검토대기 3건")
    body = dg.get_body().get_content()
    assert "R26BK00000001-000" in body and "실제 자동 발송: 보류" in body and "수집 이상: 없음" in body
    letters = [m for m in sent if m.get("X-G2B-Case")]
    assert {m["X-G2B-Case"] for m in letters} == {"R26BK00000001-000", "R26BK00000002-000"}  # A·T 만(M 제외)
    assert all(m["Subject"].startswith("[시험] ") for m in letters)
    assert {s["name"]: s["status"] for s in last["steps"]}["요약 메일"] == "성공"
    assert send.digest_to(c) == "me@example.net"


def test_reject_stale(env):
    from g2b import review

    pipeline.run(args(env, no_verify=True))
    data = json.loads((env / "findings.json").read_text())
    data["R26BK00000002-000"]["grade"] = "-"
    s = C.Store(env / "cases.db")
    n = review.reject_stale(s, reviewer="kim", yes=True, findings=data)
    assert n == 1 and s.get("R26BK00000002-000")["status"] == "기각"
    assert "더 이상 후보 아님" in s.history("R26BK00000002-000")[-1]["reason"]
    assert review.reject_stale(s, reviewer="kim", yes=True, findings=data) == 0
    s.close()


def test_prespec_registration_opinion_and_reflection(env, monkeypatch):
    from g2b import prespec

    pre = {**F("T", name="○○센터 냉난방기 구매"), "stage": "사전규격"}
    pre["meta"]["stage"] = "사전규격"
    data = {"R26BD00000001-000": pre}
    (env / "findings.json").write_text(json.dumps(data, ensure_ascii=False))
    (env / "notices.jsonl").write_text(json.dumps({"bidNtceNo": "R26BD00000001", "bidNtceOrd": "000", "stage": "사전규격",
                                                   "dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매",
                                                   "opinion_deadline": "2026-12-05 18:00:00"}, ensure_ascii=False) + "\n")
    last = pipeline.run(args(env, no_verify=True))
    s = C.Store(env / "cases.db")
    c = s.get("R26BD00000001-000")
    assert c["kind"] == "사전규격 의견" and c["opinion_deadline"] == "2026-12-05 18:00:00" and "수동 등록 필요" in c["note"]
    d = env / "letters" / "R26BD00000001-000"
    assert (d / "opinion.txt").exists() and (d / "opinion_letter.md").exists() and not (d / "letter_agency.md").exists()
    txt = (d / "opinion.txt").read_text()
    assert "[사전규격 의견]" in txt and letter.LAW["brand_local"][1] in txt and len(txt) <= prespec.OPINION_MAX + 5  # ○○시 = 지방
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert md.index("사전규격 의견 — 수동 등록 필요") < md.index("## 단계")
    # 본 공고가 올라와 연결 → 의견 반영 판정(로컬 데이터만)
    review_ = __import__("g2b.review", fromlist=["approve"])
    review_.approve(s, "R26BD00000001-000", reviewer="kim", cfg=config.Config(), findings=data)
    s.mark_sent("R26BD00000001-000", actor="human:kim", via="나라장터 사전규격 의견")
    notices = {"R26BD00000001-000": {"stage": "사전규격", "dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매"},
               "R26BK00000500-000": {"dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매"}}
    monkeypatch.setattr(prespec, "_detail", lambda nid: {"dmItemMap": {"bfSpecRegNo": "R26BD00000001"}} if nid.startswith("R26BK") else {})
    fill = " 납품 장소는 수요기관이 지정하는 곳으로 하며 기타 사항은 공고서와 시방서에 따른다." * 2
    texts = {"R26BD00000001-000": "반드시 LG ABC123 제품을 사용" + fill, "R26BK00000500-000": "동등 이상 제품을 사용" + fill}
    monkeypatch.setattr(C, "local_text", lambda nid: texts.get(nid))
    res = prespec.verify(s, notices=notices)
    c = s.get("R26BD00000001-000")
    # 연결·판정은 하되 자동 종결하지 않는다(사람 확인 후 cases close)
    assert res[0]["linked"] == "R26BK00000500-000" and res[0]["verdict"].startswith("의견 반영 추정") and c["status"] == "확인중"
    s.close()


def test_prespec_link_rules():
    from g2b import prespec

    notices = {"R26BD1-000": {"stage": "사전규격", "dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매", "bidNtceDt": "20261101"},
               "R26BK9-000": {"dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매 설치", "bidNtceDt": "20261120"},
               "R26BK8-000": {"dminsttNm": "△△군", "bidNtceNm": "○○센터 냉난방기 구매", "bidNtceDt": "20261120"},
               "R26BK7-000": {"dminsttNm": "○○시", "bidNtceNm": "○○센터 냉난방기 구매", "bidNtceDt": "20261020"}}
    nid, how = prespec.link_bid("R26BD1-000", notices["R26BD1-000"], notices, lambda n: {})
    assert nid == "R26BK9-000" and "유사도" in how  # 다른 기관·사전규격보다 이른 공고는 제외
    nid, how = prespec.link_bid("R26BD1-000", notices["R26BD1-000"], notices,
                                lambda n: {"dmItemMap": {"bfSpecRegNo": "R26BD1"}} if n == "R26BK8-000" else {})
    assert nid == "R26BK8-000" and "사전규격 등록번호" in how
    long_ = "반드시 LG 제품. " + "납품 장소는 수요기관이 지정하는 곳으로 하며 기타 사항은 공고서와 시방서에 따른다. " * 2
    r = prespec.judge_reflection({"evidence": ["반드시LG"]}, long_, long_, bid_deadline="2020-01-01")
    assert r["close"] is None and r["verdict"].startswith("미반영 추정")
    assert prespec.opinion_deadline({}, {"dlBfSpecM": {"opnnRegClseDt": "2026-12-01"}}) == "2026-12-01"


# ---------------------------------------------------------------- 추천 대기열·승인 한 번·LLM 상한·HTML


def test_priority_levels():
    from datetime import datetime, timedelta

    from g2b import priority

    now = datetime(2026, 12, 1, 9)
    case = {"nid": "X-000", "grade": "A", "deadline": (now + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}
    good = {"direct_prod": F("A")["direct_prod"], "grade": "A", "institution": {"public": True, "basis": "list"}, "confidence": "high",
            "hits": F("A")["hits"],
            "llm": {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "agree": True, "n_votes": 2, "legit_reasons": []}}
    assert priority.compute(case, good, now)["level"] == "추천"
    p = priority.compute(case, {**good, "llm": None}, now)
    assert p["level"] == "검토" and "LLM 판정" in p["missing"]
    p = priority.compute(case, {**good, "institution": {"public": True, "basis": "name"}}, now)
    assert p["level"] == "검토" and any("추정" in m for m in p["missing"])
    assert priority.compute({**case, "deadline": "2026-11-01"}, good, now)["level"] == "참고"
    assert priority.compute(case, {**good, "institution": {"public": False, "kind": "민간기업"}}, now)["level"] == "참고"
    assert priority.compute(case, {**good, "llm": {"ok": True, "verdict": "위반 가능성 낮음"}}, now)["level"] == "참고"
    assert priority.compute(case, {**good, "grade": "M"}, now)["letter"] == "sme"
    pre = {**case, "kind": "사전규격 의견", "opinion_deadline": (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")}
    rows = [{"case": case, "finding": good, "p": priority.compute(case, good, now)},
            {"case": pre, "finding": good, "p": priority.compute(pre, good, now)}]
    rows.sort(key=lambda r: (r["case"].get("kind") != priority.PRESPEC_KIND or r["p"]["level"] != "추천",) + priority.sort_key(r["p"]))
    assert rows[0]["case"].get("kind") == "사전규격 의견"  # 사전규격 추천이 맨 위


def test_review_approve_and_send_redirect_and_manual(env, monkeypatch):
    from g2b import review, send

    pipeline.run(args(env, no_verify=True))
    data = json.loads((env / "findings.json").read_text())
    s = C.Store(env / "cases.db")
    sent = []

    class T:
        def send(self, msg):
            sent.append(msg)

    monkeypatch.setenv("RESEND_API_KEY", "re_test_only")
    c = config.Config(send=config.SendCfg(enabled=True, redirect_to="me@example.net", mail_from="x@resend.dev"),
                      run=config.RunCfg(send=True))
    lines = review.approve_and_maybe_send(s, "R26BK00000001-000", reviewer="kim", cfg=c, findings=data,
                                          send_now=True, transport=T())
    text = "\n".join(lines)
    assert "시험 수신 전환 중" in text and "상태는 '승인' 그대로" in text and len(sent) == 1 and sent[0]["To"] == "me@example.net"
    assert s.get("R26BK00000001-000")["status"] == "승인"
    # 주소가 없고 발송이 꺼져 있으면 수동 접수 안내
    lines = review.approve_and_maybe_send(s, "R26BK00000002-000", reviewer="kim", cfg=config.Config(), findings=data,
                                          send_now=True, transport=T())
    text = "\n".join(lines)
    assert "바로 보낼 수 없습니다" in text and "cases sent R26BK00000002-000 --via 문서24" in text and len(sent) == 1
    s.close()


def test_apply_llm_cap_order_and_cached_only(tmp_path, monkeypatch):
    from g2b import cli, llm_judge

    f = {f"N{i}-000": {"grade": g, "direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "evidence_hash": f"h{i}", "institution": inst, "meta": {"bidNtceNm": "t"}}
         for i, (g, inst) in enumerate([("B", {}), ("A", {"public": True, "basis": "list"}), ("M", {}), ("T", {"public": True, "basis": "nara"}),
                                        ("A", {"public": True, "basis": "list"})])}
    f["N4-000"]["llm"] = {"ok": True, "evidence_hash": "h4"}  # 근거 그대로 → 다시 판정 안 함
    fp = tmp_path / "f.json"
    fp.write_text(json.dumps(f))
    called = []
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "judge", lambda nid, v, docs, **k: called.append(nid) or {"ok": True, "verdict": "위반 가능성 높음"})
    monkeypatch.setattr(cli, "_docs_from_cache", lambda nid, **k: [("a", "b")])
    monkeypatch.setattr("g2b.cases.local_deadline", lambda nid: "")
    r = cli.apply_llm(fp, limit=2)
    assert r["judged"] == 2 and r["skipped_cap"] == 2 and set(called) == {"N1-000", "N3-000"}  # A·T(공식 공공) 먼저
    out = json.loads(fp.read_text())
    assert out["N1-000"]["llm"]["evidence_hash"] == "h1" and "llm" not in out["N0-000"]
    # 캐시 전용: 실제 호출 함수가 막혀 있어 judge 가 None 을 돌려주면 '캐시 없어 건너뜀'으로 센다
    called.clear()

    def fake_judge(nid, v, docs, **k):
        return llm_judge._call_cli("p", "m", "e")[0]  # 막힌 호출 → None

    monkeypatch.setattr(llm_judge, "judge", fake_judge)
    r = cli.apply_llm(fp, limit=10, cached_only=True)
    assert r["skipped_uncached"] == 2 and r["judged"] == 0


def test_daily_html_report(env):
    last = pipeline.run(args(env, no_verify=True))
    html = (env / "daily" / f"{last['day']}.html").read_text()
    assert html.startswith("<!doctype html>") and "prefers-color-scheme: dark" in html
    assert "오늘 볼 것" in html and "<script" not in html and "http" not in html.split("<main>")[0]
    from g2b import report_html

    h = report_html.render("2026-12-01", [{"level": "추천", "grade": "A", "title": "<b>x</b>", "kind": "공문", "agency": "a", "nid": "N",
                                          "deadline_kind": "입찰 마감", "deadline": "d", "time_left": "3일 남음", "ok": ["규칙 A"],
                                          "quote": {"text": "q", "source": "s", "tag": "t"}, "llm": "", "counter": [],
                                          "draft": "p", "cmd": "python -m g2b review --approve N --send"}])
    assert "&lt;b&gt;x&lt;/b&gt;" in h and "review --approve N --send" in h


def test_doctor_login_expiry():
    from datetime import datetime

    from g2b import doctor

    now = datetime(2026, 12, 1)
    assert doctor.login_expiry({}, now)[0] == doctor.OK
    assert doctor.login_expiry({"login_expires": "2026-12-10"}, now)[0] == doctor.WARN
    assert doctor.login_expiry({"login_expires": "2027-03-01"}, now)[0] == doctor.OK
    assert doctor.login_expiry({"login_expires": "2026-11-01"}, now)[0] == doctor.BAD


def test_undecidable_when_folder_has_no_text():
    """N-10: 수집 기록이 없고 원문 폴더가 빈 공고(첨부 0개·공고상세 없음)는 판단 불가."""
    from g2b import cli
    st, note, kind = cli.attach_status({}, {})
    assert cli.undecidable(st, kind, note, has_text=False).startswith("원문 없음")
    assert cli.undecidable(st, kind, note) == ""  # 글이 있으면 기존대로
    assert cli.undecidable("원래 없음", "표준", "", has_text=True) == ""  # 공고상세만 있는 공고는 판단 가능


def test_priority_suui_small_goes_to_review():
    """N-8: 수의계약은 카드에 표시, 추정가격 2천만원 이하·미상·1인 견적은 추천 대신 검토."""
    from datetime import datetime, timedelta

    from g2b import priority

    now = datetime(2026, 12, 1, 9)
    case = {"nid": "X-000", "grade": "S", "deadline": (now + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}
    good = {"direct_prod": F("A")["direct_prod"], "grade": "S", "institution": {"public": True, "basis": "list"}, "meta": {"cntrctCnclsMthdNm": "수의계약"},
            "hits": F("S")["hits"],
            "llm": {"ok": True, "verdict": "위반 가능성 높음", "confidence": "high", "agree": True, "n_votes": 2, "legit_reasons": []}}
    p = priority.compute(case, {**good, "price": 22_090_000}, now)
    assert p["level"] == "추천" and any("수의계약" in x for x in p["ok"])
    for v in ({**good, "price": 18_000_000}, {**good, "price": 0},
              {**good, "price": 44_200_000, "suui": {"method": "수의시담", "one": True}}):
        p = priority.compute(case, v, now)
        assert p["level"] == "검토" and any("수의계약" in m for m in p["missing"]), p


def test_apply_llm_daily_cap_across_runs(tmp_path, monkeypatch):
    """같은 날 두 번 실행해도 새 호출은 하루 limit 건까지. 넘으면 캐시 판정만 쓴다."""
    from g2b import cli, llm_judge

    def findings(n, prefix):
        return {f"{prefix}{i}-000": {"grade": "A", "direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"],
                                     "evidence_hash": f"{prefix}{i}", "institution": {"public": True, "basis": "list"},
                                     "meta": {"bidNtceNm": "t"}} for i in range(n)}

    cache = {"C0-000"}  # 캐시에 판정이 있는 공고

    def fake_judge(nid, v, docs, **k):
        if nid in cache:
            return {"ok": True, "verdict": "위반 가능성 높음", "cached": True}
        r, _ = llm_judge._call_cli("p", "m", "e")  # 막혀 있으면 (None, ...)
        return r and {"ok": True, "verdict": "위반 가능성 높음"}

    monkeypatch.setattr(llm_judge, "_call_cli", lambda *a, **k: ({"ok": True}, {}))
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "judge", fake_judge)
    monkeypatch.setattr(cli, "_docs_from_cache", lambda nid, **k: [("a", "b")])
    monkeypatch.setattr("g2b.cases.local_deadline", lambda nid: "")
    fp = tmp_path / "f.json"
    fp.write_text(json.dumps(findings(3, "A")))
    r = cli.apply_llm(fp, limit=3)
    assert r["called"] == 3 and cli._judge_usage()["calls"] == 3
    fp.write_text(json.dumps({**findings(2, "B"), **findings(1, "C")}))
    r = cli.apply_llm(fp, limit=3)  # 같은 날 두 번째 실행: 새 호출 0, 캐시 1건만
    assert r["called"] == 0 and r["cached"] == 1 and r["skipped_cap"] == 2 and r["day_used"] == 3
    assert llm_judge._call_cli("p", "m", "e")[0] == {"ok": True}  # 막았던 호출 함수는 되돌린다
    monkeypatch.setattr(cli.time, "strftime", lambda f: "2099-01-01")  # 날짜가 바뀌면 다시 0부터
    assert cli._judge_usage()["calls"] == 0



def test_claude_bin_prefers_newest(monkeypatch, tmp_path):
    from g2b import llm_judge

    paths = []
    for name, v in (("old", "2.1.278"), ("new", "2.1.337"), ("mid", "2.1.300")):
        p = tmp_path / name / "claude"
        p.parent.mkdir()
        p.write_text(f"#!/bin/sh\necho '{v} (Claude Code)'\n")
        p.chmod(0o755)
        paths.append(str(p))
    monkeypatch.setattr(llm_judge, "_BIN_CACHE", {})
    assert llm_judge._pick_newest([paths[0], None, str(tmp_path / "missing"), paths[1], paths[2]]) == paths[1]
    assert llm_judge._pick_newest([paths[0]]) == paths[0] and llm_judge._pick_newest([None]) is None


def test_config_error_pattern():
    from g2b import llm_judge

    assert llm_judge.CONFIG_ERROR.search("CLI 오류: success API Error: 400 Claude Code 2.1.278 does not support this model")
    assert not llm_judge.CONFIG_ERROR.search("시간 초과(600초)")


def test_prewarm_parse_cache_matches_sequential(tmp_path, monkeypatch):
    """병렬로 미리 채운 파싱 캐시는 순차 파싱과 같고, 그 뒤 탐지는 캐시만 읽는다."""
    from g2b import cli

    monkeypatch.setattr(cli, "PARSE_CACHE", tmp_path / "pc")
    monkeypatch.setattr(cli, "TEXT", tmp_path / "text")
    folders = []
    for i in range(9):
        f = tmp_path / "raw" / f"R26BK0000{i:04d}-000"
        f.mkdir(parents=True)
        (f / "규격서.txt").write_text(f"삼성 LS27A600 모니터 {i}")
        folders.append(f)
    r = cli.prewarm_parse_cache(folders, "g2b", workers=2, log=lambda *_: None)
    assert r["stale"] == 9 and r["errors"] == []
    assert all(cli._cache_fresh(f, tmp_path / "text" / "g2b" / f.name) for f in folders)
    cached = [cli._scan_folder(f, tmp_path / "text" / "g2b" / f.name) for f in folders]
    monkeypatch.setattr(cli, "PARSE_CACHE", tmp_path / "pc2")
    fresh = [cli._scan_folder(f, tmp_path / "text2" / f.name) for f in folders]
    assert cached == fresh
    # 이미 최신이면 다시 파싱하지 않는다
    monkeypatch.setattr(cli, "PARSE_CACHE", tmp_path / "pc")
    assert cli.prewarm_parse_cache(folders, "g2b", workers=2, log=lambda *_: None)["stale"] == 0


def test_detail_deadline_reads_linked_notice_raw():
    """연계기관 공고는 마감이 dmItemMap 이 아니라 _raw 의 연계기관 상세 응답에 있다."""
    from g2b import cases, linked

    assert cases.detail_deadline({"dmItemMap": {"slprRcptDdlnDt": "2026-12-09 10:00"}}) == "2026-12-09 10:00"
    linked_detail = {"_raw": [{"url": "x/selectLinkInstBidPbancDtl.do",
                               "data": {"ErrorMsg": "ok", "dlUntyBidPbancM": {"slprRcptDdlnDt": "2026/12/09 10:00"}}}]}
    assert cases.detail_deadline(linked_detail) == "2026/12/09 10:00"
    assert cases.detail_deadline({"_raw": [{"data": None}, "x"]}) == ""
    assert cases.detail_deadline(None) == ""
    assert linked._closed({"_raw": [{"data": {"m": {"slprRcptDdlnDt": "2000/01/01 10:00"}}}]}) is True
    assert linked._closed({}) is False


def test_parallel_scan_matches_sequential(tmp_path, monkeypatch):
    """탐지를 프로세스 풀로 나눠도 순차 탐지와 보고서 행·findings 가 같다."""
    from g2b import cli

    for name, sub in (("DATA", "data"), ("RAW", "data/raw"), ("TEXT", "text"), ("PARSE_CACHE", "pc")):
        monkeypatch.setattr(cli, name, tmp_path / sub)
    folders, notices = [], {}
    for i in range(52):
        nid = f"R26BK0001{i:04d}-000"
        f = tmp_path / "data" / "raw" / nid
        f.mkdir(parents=True)
        (f / "규격서.txt").write_text("직접생산 확인 증명서를 제출하여야 한다. 삼성 LS27A600 모니터 납품" if i % 3 else "일반 사무용품")
        folders.append(f)
        notices[nid] = {"bidNtceNm": f"모니터 구매 {i}", "dminsttNm": "서울특별시"}
    cap = {}
    monkeypatch.setattr(cli, "_write_report", lambda rows, fs, a, b: cap.update(rows=rows, findings=fs))
    monkeypatch.setenv("G2B_PARSE_WORKERS", "1")
    cli._scan(folders, notices, "g2b")
    seq = (cap["rows"], cap["findings"])
    monkeypatch.setenv("G2B_PARSE_WORKERS", "2")
    par = cli._analyze_all(folders, notices, "g2b", workers=2, log=lambda *_: None)
    assert len(par) == 52
    cli._scan(folders, notices, "g2b")
    assert (cap["rows"], cap["findings"]) == seq
    assert any(v["hits"] for v in seq[1].values())  # 탐지 근거가 있는 공고도 같게 나온다


def test_run_lock_waits_for_short_holder(tmp_path):
    """정기 실행은 대시보드가 잠깐 잡은 잠금이 풀릴 때까지 기다리고, 기다리지 않으면 바로 Locked."""
    import threading
    import time as _t

    from g2b import pipeline

    lock = tmp_path / "run.lock"
    held, release = threading.Event(), threading.Event()

    def holder():
        with pipeline.run_lock(lock):
            held.set()
            release.wait(5)

    th = threading.Thread(target=holder)
    th.start()
    held.wait(5)
    with pytest.raises(pipeline.Locked):
        with pipeline.run_lock(lock):
            pass
    threading.Timer(0.3, release.set).start()
    t0 = _t.time()
    with pipeline.run_lock(lock, wait=5):
        assert _t.time() - t0 >= 0.2
    th.join(5)


def test_archive_member_names_are_nfc():
    """macOS 에서 만든 ZIP(NFD 이름)도 문서 이름 규칙(공통 규정 문서 제외 등)이 맞도록 NFC 로 읽는다."""
    import io
    import unicodedata
    import zipfile

    from g2b import detect, extract

    nfd = unicodedata.normalize("NFD", "물품구매계약 일반조건.txt")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo(nfd), "우수제품 성능인증 일반론")
    res = extract.extract_bytes(buf.getvalue(), "관련규정.zip")
    names = [c.name for c in res.children]
    assert names == ["물품구매계약 일반조건.txt"]
    assert detect.GENERIC_RULE_DOC.search(names[0])


def test_rule_bundle_name_gives_exemption_but_its_body_does_not():
    """'관련규정_…_수의(우수)_…' 묶음은 이름의 사유만 예외 신호로 쓰고, 묶음 안 지침 본문의 일반론은 예외로 보지 않는다."""
    from g2b import detect

    body_doc = "관련규정_국가계약법_수의(자활용사촌)_시운전_국가/3_품질관리 특수조건(조달청지침).hwp"
    assert detect.GENERIC_RULE_DOC.search(body_doc)
    assert detect.rule_bundle_exemption([(body_doc, "다만, 성능보험가입 제품의 성능인증 내용")]) == ""
    good = "관련규정_지방계약법_수의(우수)_시운전_지방/4_추가특수조건(조달청공고).hwp"
    assert detect.rule_bundle_exemption([("공고문.hwp", ""), (good, "")]) == "우수"
    assert detect.rule_bundle_exemption([("규격서.hwp", "관련규정_지방계약법_수의(우수)")]) == ""
