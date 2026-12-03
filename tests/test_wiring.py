"""탐지 쪽 감사 수정(14·17·22, LLM 2회 일치) 연결 시험."""
import io
import json
import zipfile
from datetime import datetime, timedelta

import pytest

from g2b import cli, config, letter, ops, priority, send

NOW = datetime(2026, 12, 1, 9)


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, b in members.items():
            z.writestr(n, b)
    return buf.getvalue()


# ---------------------------------------------------------------- 22 LLM 문서 = 탐지 문서(ZIP 안 이름)


def test_22_llm_docs_keep_zip_member_names_without_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "RAW", tmp_path / "raw")
    monkeypatch.setattr(cli, "TEXT", tmp_path / "text")
    monkeypatch.setattr(cli, "PARSE_CACHE", tmp_path / "pc")
    d = tmp_path / "raw" / "N-000"
    d.mkdir(parents=True)
    (d / "첨부1.zip").write_bytes(_zip({"규격서.txt": "반드시 LG 제품".encode()}))
    docs = cli._docs_from_cache("N-000", title="모니터 구매")
    names = [n for n, _ in docs]
    assert "규격서.txt" in names and "첨부1.zip" not in names and ("공고명", "모니터 구매") in docs


# ---------------------------------------------------------------- 14 일부만 읽은 첨부


class _Node:
    def __init__(self, name, kind="pdf", text="본문", error="", partial=False, note=""):
        self.name, self.kind, self.text, self.error, self.partial, self.note = name, kind, text, error, partial, note
        self.skipped, self.children = False, []

    def flat(self):
        yield self

    def all_text(self):
        return self.text


def test_14_partial_nodes_are_counted(tmp_path, monkeypatch):
    d = tmp_path / "raw" / "N-000"
    d.mkdir(parents=True)
    (d / "a.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(cli.extract, "extract_file", lambda p: _Node("a.pdf", partial=True, note="OCR 쪽수 상한 10쪽(전체 30쪽)"))
    docs, stats = cli._parse_folder(d, tmp_path / "text" / "N-000")
    assert stats["partial"] == ["a.pdf: OCR 쪽수 상한 10쪽(전체 30쪽)"] and docs


def test_14_partial_holds_send_and_priority():
    base = {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "A", "institution": {"public": True, "basis": "list"}, "confidence": "high",
            "hits": [{"source": "규격서.hwp", "snippet": "납품물품은 LG ABC123 제품으로 한다."}],
            "llm": {"ok": True, "verdict": "위반 가능성 높음", "agree": True, "n_votes": 2, "legit_reasons": []}}
    case = {"nid": "X-000", "grade": "A", "deadline": (NOW + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}
    assert priority.compute(case, base, NOW)["level"] == "추천"
    p = priority.compute(case, {**base, "parse_partial": ["a.pdf: OCR 쪽수 상한"]}, NOW)
    assert p["level"] == "검토" and any("일부만 읽음" in m for m in p["missing"])
    c = config.Config(sender=config.Sender(name="n", person="p", phone="1"),
                      send=config.SendCfg(enabled=True, smtp_host="h", mail_from="a@b.org", channel="smtp"))
    R = send.hold_reasons(case, {**base, "parse_partial": ["a.pdf: OCR 쪽수 상한"]}, c, now=NOW, to="x@y.kr", sent_today=0)
    assert any("첨부 일부만 읽음" in r for r in R)


# ---------------------------------------------------------------- 17 공문 첨부 수집 해제 상한


def test_17_walk_raw_respects_limits(tmp_path, monkeypatch):
    from g2b import extract

    monkeypatch.setattr(extract, "MAX_ZIP_MEMBER", 1024)
    d = tmp_path / "raw" / "N-000"
    d.mkdir(parents=True)
    (d / "첨부1.zip").write_bytes(_zip({"큰파일.hwp": b"x" * 4096, "규격서.hwp": b"y" * 10}))
    out = letter.collect_attachments("N-000", ["큰파일.hwp", "규격서.hwp"], tmp_path / "att", d)
    got = {a["source"]: a for a in out}
    assert got["규격서.hwp"]["saved"] and not got["큰파일.hwp"]["saved"]
    assert "상한" in got["큰파일.hwp"].get("note", "")


def test_17_walk_raw_reads_only_wanted_members(tmp_path, monkeypatch):
    d = tmp_path / "raw" / "N-000"
    d.mkdir(parents=True)
    (d / "첨부1.zip").write_bytes(_zip({f"m{i}.txt": b"z" for i in range(20)} | {"규격서.hwp": b"y"}))
    read = []
    real = zipfile.ZipFile.read

    def spy(self, name, *a, **k):
        read.append(getattr(name, "filename", name))
        return real(self, name, *a, **k)

    monkeypatch.setattr(zipfile.ZipFile, "read", spy)
    letter.collect_attachments("N-000", ["규격서.hwp"], tmp_path / "att", d)
    assert read == ["규격서.hwp"]


# ---------------------------------------------------------------- LLM 2회 일치·B 는 추천 아님


def _case():
    return {"nid": "X-000", "grade": "A", "deadline": (NOW + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")}


def _f(**llm):
    return {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "A", "institution": {"public": True, "basis": "list"},
            "hits": [{"source": "규격서.hwp", "snippet": "납품물품은 LG ABC123 제품으로 한다."}],
            "llm": {"ok": True, "verdict": "위반 가능성 높음", "legit_reasons": [], **llm}}


def test_llm_two_vote_agreement_required_for_recommend():
    assert priority.compute(_case(), _f(agree=True, n_votes=2), NOW)["level"] == "추천"
    p = priority.compute(_case(), _f(agree=None, n_votes=1), NOW)
    assert p["level"] == "검토" and any("1회" in m for m in p["missing"])
    v = _f(agree=False, n_votes=2)
    v["llm"]["verdict"] = "판단 불가"
    p = priority.compute(_case(), v, NOW)
    assert p["level"] == "검토" and any("엇갈림" in m for m in p["missing"])


@pytest.mark.parametrize("grade", ["B", "C", "P"])
def test_bcp_never_recommended_even_with_high_llm(grade):
    v = {**_f(agree=True, n_votes=2), "grade": grade}
    assert priority.compute({**_case(), "grade": grade}, v, NOW)["level"] != "추천"


def test_card_shows_split_verdict():
    v = _f(agree=False, n_votes=2)
    v["llm"]["verdict"] = "판단 불가"
    r = {"case": {**_case(), "title": "t", "agency": "a", "status": "검토대기"}, "finding": v, "p": priority.compute(_case(), v, NOW)}
    assert "판정 엇갈림" in priority.card(r)["llm"]


# ---------------------------------------------------------------- 5 LLM 연속 실패 신호


def test_llm_failure_streak_alert():
    h = [{"llm": {"judged": 3, "failed": 0}}, {"llm": {"judged": 0, "failed": 5}}, {"llm": {"judged": 0, "failed": 2}}]
    assert ops.llm_failure_streak(h) == 2
    assert ops.llm_failure_streak(h + [{"llm": {"judged": 1, "failed": 1}}]) == 0
    assert ops.llm_failure_streak([{"llm": {"status": "미적용"}}]) == 0


def test_cached_only_never_calls_llm_even_for_second_vote(tmp_path, monkeypatch):
    """2회 판정의 둘째 판정은 다른 캐시 키를 쓴다 — 캐시 전용 모드에서 어떤 호출도 나가면 안 된다."""
    from g2b import llm_judge

    fp = tmp_path / "f.json"
    fp.write_text(json.dumps({"N1-000": {"direct_prod": ["[공고서.hwpx] 직접생산확인증명서를 소지한 자"], "grade": "A", "evidence_hash": "h", "meta": {"bidNtceNm": "t"}}}))
    monkeypatch.setattr(llm_judge, "available", lambda: True)
    monkeypatch.setattr(llm_judge, "backend", lambda: "claude-cli")
    monkeypatch.setattr(cli, "_docs_from_cache", lambda nid, **k: [("규격서.txt", "반드시 LG 제품을 사용")])
    monkeypatch.setattr(llm_judge, "CACHE", tmp_path / "cache")
    # 1회차(기본 프롬프트)만 캐시에 있고 2회차는 없는 상황
    import os

    v = json.loads(fp.read_text())["N1-000"]
    docs = cli._docs_from_cache("N1-000", title="t")
    key = llm_judge._cache_key("claude-cli", os.environ.get("G2B_LLM_MODEL", llm_judge.MODEL),
                               os.environ.get("G2B_LLM_EFFORT", "high"), llm_judge.build_prompt("N1-000", v, docs))
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / f"{key}.json").write_text(json.dumps({"raw": "{}", "meta": {}}))
    live = []
    monkeypatch.setattr(llm_judge, "_call_cli", lambda *a, **k: live.append(1) or ("{}", {}))
    monkeypatch.setattr(llm_judge, "_call_api", lambda *a, **k: live.append(1) or ("{}", {}))
    r = cli.apply_llm(fp, limit=5, cached_only=True)
    assert live == [] and r["judged"] == 0 and r["skipped_uncached"] == 1 and r["failed"] == 0


def test_parse_cache_signature_ignores_parser_mtime(tmp_path, monkeypatch):
    # 결과가 같은 파서 수정(로그·주석)으로 캐시 전체가 무효가 되지 않게 버전으로만 판단한다
    import os

    from g2b import cli, extract

    (tmp_path / "a.txt").write_text("x")
    before = cli._folder_signature(tmp_path)
    st = os.stat(extract.__file__)
    os.utime(extract.__file__, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    try:
        assert cli._folder_signature(tmp_path) == before
    finally:
        os.utime(extract.__file__, ns=(st.st_atime_ns, st.st_mtime_ns))
    monkeypatch.setattr(extract, "PARSER_VERSION", "changed")
    assert cli._folder_signature(tmp_path) != before
