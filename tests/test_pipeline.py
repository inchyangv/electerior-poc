"""R-1 일일 파이프라인: 단계 격리, 잠금, 중복 없는 재실행, 승인·송부 없음."""
import argparse
import json

import pytest

from g2b import cases as C
from g2b import config, grades, letter, pipeline


def F(grade, inst=None, name="공고"):
    v = {"grade": grade, "meta": {"bidNtceNm": name, "dminsttNm": "○○시"}, "direct_prod": [], "mfg_only": False,
         "competition_items": [], "hits": [{"brand": "LG", "matched": "LG", "models": ["ABC123"], "mandate": True,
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
    return tmp_path


def args(tmp, **kw):
    a = dict(since="1d", no_collect=True, no_scan=True, no_llm=True, no_verify=False,
             out=str(tmp / "daily"), db=str(tmp / "cases.db"), lock=str(tmp / "run.lock"))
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
    monkeypatch.setattr(pipeline, "step_collect", lambda since: {"_status": "미적용", "_message": "browser.collect() 없음"})
    last = pipeline.run(args(env, no_scan=False, no_collect=False))
    st = {s["name"]: s["status"] for s in last["steps"]}
    assert st["탐지"] == "실패" and st["수집"] == "미적용" and st["등록"] == "성공"
    assert last["failed"] == ["탐지"]
    md = (env / "daily" / f"{last['day']}.md").read_text()
    assert "탐지 고장" in md and "미적용 단계" in md


def test_lock_prevents_concurrent_run(env):
    with pipeline.run_lock(env / "run.lock"):
        with pytest.raises(pipeline.Locked):
            pipeline.run(args(env))


def test_parse_since():
    assert pipeline.parse_since("1d") == 1 and pipeline.parse_since("3") == 3 and pipeline.parse_since(None) is None
    with pytest.raises(argparse.ArgumentTypeError):
        pipeline.parse_since("yesterday")


def test_verify_step_uses_only_active_cases(env, monkeypatch):
    called = []
    monkeypatch.setattr(C, "verify", lambda store, **kw: called.append(1) or [])
    pipeline.run(args(env))
    assert called == []  # 송부된 사건이 없으면 나라장터에 접속하지 않는다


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
