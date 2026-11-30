"""L-1 설정·수신처, L-2 출력 형식(MD·DOCX·review.md·붙임 사본)."""
import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pytest

from g2b import config, letter

ROOT = Path(__file__).resolve().parent.parent
FINDINGS = ROOT / "data" / "findings_g2b.json"

V = {
    "grade": "A",
    "meta": {"bidNtceNm": "공기조화기 구매", "dminsttNm": "한국○○진흥원", "ntceInsttNm": "조달청", "bidNtceDt": "20260930131009"},
    "direct_prod": ["[공고서.hwpx] 직접생산확인증명서[공기조화기(4010170901)]를 소지한 자"],
    "mfg_only": True,
    "competition_items": ["공기조화기(4010170901)"],
    "hits": [
        {"brand": "LG", "matched": "LG", "models": ["E-8007"], "equiv": False, "compat": False, "mandate": False,
         "snippet": "LG전자 규격 LG(68)- E-8007에 준하여 제작한다.", "source": "시방서.hwp"},
    ],
    "parse_errors": [],
}


def cfg_full():
    return config.Config(
        sender=config.Sender(name="○○협동조합 이사장", org="○○협동조합", person="홍길동", phone="02-000-0000", email="a@example.org"),
        letter=config.LetterCfg(reply_days=14, docno_format="{prefix} 제{year}-{seq:03d}호", docno_prefix="○○조합"),
    )


def test_config_missing_file_gives_blanks(tmp_path):
    c = config.load(tmp_path / "none.toml")
    assert c.sender.name == "" and c.reply_deadline() == "" and c.docno(1) == ""


def test_config_example_parses():
    c = config.load(ROOT / "config.example.toml")
    assert c.letter.reply_days == 14 and c.sender.name == ""


def test_config_values(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text('[sender]\nname = "조합"\nunknown = 1\n[letter]\nreply_days = 7\ndocno_format = "{prefix}-{year}-{seq:03d}"\ndocno_prefix = "가"\n')
    c = config.load(p)
    assert c.sender.name == "조합"
    assert c.reply_deadline(date(2026, 11, 30)) == "2026. 12. 07."
    assert c.docno(5, today=date(2026, 1, 1)) == "가-2026-005"


def test_build_blank_without_config():
    t = letter.build("R26BK00000001-000", V, cfg=config.Config(), local=False, today=date(2026, 11, 30))
    assert "(문서번호)" in t and "(발신 명의)" in t and "(    년   월   일)" in t and "(성명)" in t
    assert "검토 메모" not in t


def test_build_fills_from_config_and_contact():
    ci = {"inst": "한국○○진흥원", "dept": "경영지원부", "name": "조**", "tel": "070-0000-0000", "email": "a@b.kr",
          "pbanc": {"inst": "조달청", "dept": "전기전자구매과", "name": "김**", "tel": ""}}
    t = letter.build("R26BK00000001-000", V, cfg=cfg_full(), contact_info=ci, docno="○○조합 제2026-001호",
                     local=False, today=date(2026, 11, 30))
    assert "문서번호  ○○조합 제2026-001호" in t
    assert "참조  수요기관 담당 한국○○진흥원 경영지원부 조** (☎ 070-0000-0000, a@b.kr)" in t
    assert "참조  공고 담당 조달청 전기전자구매과 김**" in t
    assert "회신 기한: 2026. 12. 14." in t
    assert "발신  ○○협동조합 이사장" in t and "홍길동" in t and "02-000-0000" in t


def test_law_text_is_verbatim():
    t = letter.build("R26BK00000001-000", V, cfg=config.Config(), local=False)
    for key in ("brand", "direct"):
        name, text = letter.LAW[key]
        assert f"{name}: {text}" in t
    t = letter.build("R26BK00000001-000", {**V, "grade": "T"}, cfg=config.Config(), local=True)
    name, text = letter.LAW["brand_local"]
    assert f"{name}: {text}" in t and letter.LAW["brand"][0] not in t


def test_law_dictionary_unchanged():
    # 원문 대조를 마친 문구 — 바뀌면 이 시험이 깨진다
    assert letter.LAW["brand"][1].startswith("계약담당공무원은 \"물품의 제조·구매입찰시 부당하게 특정상표 또는 특정규격 또는 모델을 지정하여")
    assert "제11조제2항제3호" in letter.LAW["direct"][1]
    assert "중소기업자만을 대상으로 하는 제한경쟁" in letter.LAW["compete"][1]
    assert "동등 이상의 물품을 납품하더라도 이를 인정하지 아니하는 사례" in letter.LAW["brand_local"][1]


def test_grade_not_letter_target():
    with pytest.raises(ValueError):
        letter.build("X-000", {**V, "grade": "C"})


def test_regime_fallback_uses_detail_law(monkeypatch):
    import builtins

    real = builtins.__import__

    def no_inst(name, *a, **k):  # institution 모듈이 없는 환경 흉내
        if name.endswith("institution") or (a and a[2] and "institution" in a[2]):
            raise ImportError
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_inst)
    assert letter.regime({"dminsttNm": "한국○○진흥원"}, {"dmItemMap": {"lcrtTyNm": "지방계약법"}})[0] is True
    assert letter.regime({"dminsttNm": "대구광역시 북구"}, {"dmItemMap": {"lcrtTyNm": "국가계약법"}})[0] is False
    assert letter.regime({"dminsttNm": "대구광역시 북구"}, {}) == (True, "기관명으로 추정")


def _nested_zip():
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("시방서.hwp", b"HWP-BYTES")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr("공고서.hwpx", b"HWPX-BYTES")
        z.writestr("규격서 외.zip", inner.getvalue())
    return outer.getvalue()


def test_collect_attachments_from_nested_zip(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "첨부1.zip").write_bytes(_nested_zip())
    out = letter.collect_attachments("X-000", ["공고서.hwpx", "시방서.hwp", "없는파일.pdf"], tmp_path / "att", raw)
    got = {a["source"]: a for a in out}
    assert (tmp_path / "att" / "시방서.hwp").read_bytes() == b"HWP-BYTES"
    assert (tmp_path / "att" / "공고서.hwpx").read_bytes() == b"HWPX-BYTES"
    assert "규격서 외.zip" in got["시방서.hwp"]["origin"]
    assert got["없는파일.pdf"]["saved"] == ""


def test_write_letters_layout(tmp_path, monkeypatch):
    nid = "R26BK00000001-000"
    raw = tmp_path / "raw" / nid
    raw.mkdir(parents=True)
    (raw / "첨부1.zip").write_bytes(_nested_zip())
    monkeypatch.setattr(letter, "RAW", tmp_path / "raw")
    monkeypatch.setattr(letter, "DETAIL", tmp_path / "detail")
    monkeypatch.setattr(letter, "NOTICES", tmp_path / "notices.jsonl")
    p = letter.write_letters(nid, V, ("agency", "sme"), config.Config(), out_root=tmp_path / "letters")
    d = tmp_path / "letters" / nid
    assert (d / "letter_agency.md").exists() and (d / "letter_sme.md").exists()
    assert (d / "review.md").exists() and "검토 메모" in (d / "review.md").read_text()
    assert "검토 메모" not in (d / "letter_agency.md").read_text()
    assert (d / "attachments" / "시방서.hwp").exists() and (d / "attachments" / "공고서.hwpx").exists()
    pytest.importorskip("docx")
    import docx

    assert len(p["docx"]) == 2
    body = "\n".join(par.text for par in docx.Document(str(d / "letter_agency.docx")).paragraphs)
    assert "입찰공고 규격 관련 시정 요청" in body and letter.LAW["brand"][1] in body


# ---------------------------------------------------------------- 실제 사례(수집 데이터가 있을 때만)

real = pytest.mark.skipif(not FINDINGS.exists(), reason="data/findings_g2b.json 없음")


@real
def test_real_case_a_R26BK01744198(tmp_path):
    f = json.loads(FINDINGS.read_text())
    v = f.get("R26BK01744198-000")
    if not v or v.get("grade") != "A":
        pytest.skip("탐지 결과가 바뀜 — test_g2b 회귀 시험 참고")
    p = letter.write_letters("R26BK01744198-000", v, ("agency",), config.Config(), out_root=tmp_path)
    t = Path(p["letters"][0]).read_text()
    assert "LG전자" in t and "직접생산 확인을 요구" in t and letter.LAW["brand"][0] in t  # 국가계약
    saved = [a for a in p["attachments"] if a["saved"]]
    assert any("시방서" in a["source"] for a in saved)


@real
def test_real_case_t_R26BK01863166(tmp_path):
    f = json.loads(FINDINGS.read_text())
    v = f.get("R26BK01863166-000")
    if not v or v.get("grade") != "T":
        pytest.skip("탐지 결과가 바뀜")
    p = letter.write_letters("R26BK01863166-000", v, ("agency",), config.Config(), out_root=tmp_path)
    t = Path(p["letters"][0]).read_text()
    assert "반드시 LG에서 개발된 분지관 세트" in t and letter.LAW["brand_local"][0] in t  # 지방계약


def test_model_only_hit_citation():
    h = {"brand": "(모델단독)", "matched": "ZR310KCE", "models": ["ZR310KCE"], "model_only": True, "mandate": True,
         "equiv": False, "compat": False, "snippet": "압축기 ZR310KCE 사용", "source": "규격서.hwp"}
    assert letter.hit_tag(h) == "모델 지정 ZR310KCE"
    t = letter.build("R26BK00000001-000", {**V, "grade": "T", "hits": [h]}, cfg=config.Config(), local=False)
    assert "(모델 지정 ZR310KCE)" in t and "(모델단독)" not in t
    assert letter.hit_tag(V["hits"][0]) == "LG E-8007"
