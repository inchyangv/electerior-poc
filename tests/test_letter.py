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
    for blank in ("(발신 기관명)", "(문서번호)", "(발신 명의)", "(    .   .   .)", "(직위) (성명)", "(우편번호) (주소)", "(연락처)"):
        assert blank in t, blank
    assert "검토 메모" not in t


def test_build_fills_from_config_and_contact():
    ci = {"inst": "한국○○진흥원", "dept": "경영지원부", "name": "조**", "tel": "070-0000-0000", "email": "a@b.kr",
          "pbanc": {"inst": "조달청", "dept": "전기전자구매과", "name": "김**", "tel": ""}}
    t = letter.build("R26BK00000001-000", V, cfg=cfg_full(), contact_info=ci, docno="○○조합 제2026-001호",
                     local=False, today=date(2026, 11, 30))
    assert "시행  ○○조합 제2026-001호(2026. 11. 30.)    접수" in t
    assert "수신  한국○○진흥원장(경영지원부장)" in t
    assert "  바. 수요기관 담당: 한국○○진흥원 경영지원부 조**(전화 070-0000-0000, a@b.kr)" in t
    assert "  사. 공고 담당: 조달청 전기전자구매과 김**" in t
    assert "회신 기한: 2026. 12. 14." in t
    assert "게시일시: 2026. 9. 30. 13:10" in t  # 영 제7조제5항 날짜·시간 표기
    p = letter.parse_letter(t)
    assert p["sign"] == "○○협동조합 이사장" and p["head"][0] == "○○협동조합"
    assert "홍길동" in p["foot"][0] and "전화번호(02)000-0000 / a@example.org" in p["foot"]


def test_layout_follows_form():
    """별지 제1호서식 순서: 행정기관명 → 수신 → (경유) → 제목 → 선 → 본문 … 끝. → 발신명의 → 굵은 선 → 결문."""
    t = letter.build("R26BK00000001-000", V, cfg=config.Config(), local=False, today=date(2026, 11, 30))
    lines = t.split("\n")
    i = {k: next(n for n, x in enumerate(lines) if x.startswith(k)) for k in ("수신  ", "(경유)", "제목  ", "1. ", "붙임  ")}
    assert lines[0] == "(발신 기관명)" and i["수신  "] < i["(경유)"] < i["제목  "] < i["1. "] < i["붙임  "]
    assert lines[i["제목  "] + 1] == letter.RULE and lines[-1] == letter.RULE
    p = letter.parse_letter(t)
    # 본문 항목: 1. 2. 3. 4. 5. 이 왼쪽 기본선, 가. 나. 는 2타(공백 2칸), 1) 2) 는 4칸
    tops = [x.split(" ", 1)[0] for x in p["body"] if x[:1].isdigit()]
    assert tops == ["1.", "2.", "3.", "4.", "5."]
    assert any(x.startswith("  가. ") for x in p["body"]) and not any(x.startswith(" 가.") for x in p["body"])
    # "끝." 은 마지막 붙임 줄 끝에 2칸(한 글자) 띄우고, 붙임 둘 이상이면 1. 2. 로 구분
    assert p["body"][-1].endswith(" 사본 1부.  끝.") and p["body"][-1].startswith("      2. ")
    assert p["body"][-2] == "붙임  1. 공고서.hwpx 사본 1부."
    assert t.count("끝.") == 1
    assert p["sign"] == "(발신 명의)" and p["foot"][-1].startswith("(연락처)")
    # send.py 는 '제목' 줄로 메일 제목을 만든다
    import re
    assert re.search(r"^제목\s+(.+)$", t, re.M).group(1).startswith("입찰공고 직접생산 관련 확인 및 시정 요청(")


def test_single_item_has_no_symbol_and_no_attachment_puts_end_on_body():
    t = letter.build("R26BK00000001-000", {**V, "grade": "T", "direct_prod": []}, cfg=config.Config(), local=True,
                     today=date(2026, 11, 30), n_attach=0)
    body = letter.parse_letter(t)["body"]
    k = body.index("4. 관계 법령")
    assert body[k + 1].startswith("  「지방자치단체 입찰 및 계약집행기준」")  # 항목이 하나면 기호 없이
    assert "붙임" not in t and "회신 기한: (    .   .   .)" in t
    assert body[-1].endswith("문서로 통지하여 주시기 바랍니다.  끝.") and "「민원 처리에 관한 법률」 제8조" in body[-1]


def test_sme_letter_heading():
    t = letter.build("R26BK00000001-000", {**V, "grade": "M"}, "sme", cfg=config.Config(), local=False)
    assert "수신  관할 지방중소벤처기업청장(공공구매업무담당과장)" in t
    assert "제목  공공기관 입찰공고의 중소기업제품 구매 관련 법령 위반 의심 사항 신고(한국○○진흥원)" in t
    assert "회신 기한" not in t and t.count("끝.") == 1


def test_recipient_and_formats():
    assert letter.agency_head("대구광역시 북구") == "대구광역시 북구청장"
    assert letter.agency_head("경기도") == "경기도지사" and letter.agency_head("대구광역시") == "대구광역시장"
    assert letter.agency_head("서울특별시교육청") == "서울특별시교육감" and letter.agency_head("가평군") == "가평군수"
    assert letter.agency_head("한국○○진흥원") == "한국○○진흥원장" and letter.agency_head("조달청") == "조달청장"
    assert letter.agency_head("○○") == "○○의 장"
    assert letter.dept_head("재무과") == "재무과장" and letter.dept_head("") == "계약업무담당과장"
    assert letter.fmt_dt("20261127184142") == "2026. 11. 27. 18:41"
    assert letter.fmt_dt("2026-12-08 10:00:00") == "2026. 12. 8. 10:00"
    assert letter.fmt_date(date(2026, 1, 5)) == "2026. 1. 5."
    assert letter.fmt_tel("02-000-0000") == "(02)000-0000" and letter.fmt_tel("053-665-2000") == "(053)665-2000"


FULL_TOML = """
[sender]
name = "○○협동조합 이사장"
org = "○○협동조합"
person = "홍길동"
position = "과장"
phone = "02-123-4567"
fax = "02-123-4568"
email = "info@example.org"
address = "서울특별시 ○○구 ○○로 12"
postcode = "04500"
homepage = "www.example.org"

[letter]
reply_days = 14
seal_mark = "직인생략"
signers = ["과장 홍길동", "사무국장 김○○", "전결 이사장 박○○"]
cooperators = ["회계팀장 이○○"]
disclosure = "공개"
slogan = "공정한 공공구매"
recipient_dept = "계약팀장"
"""


def test_letter_options_from_config_file(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(FULL_TOML)
    cfg = config.load(p)
    o = letter.letter_options(cfg)
    assert o["letter"]["seal_mark"] == "직인생략" and o["sender"]["postcode"] == "04500"
    t = letter.build("R26BK00000001-000", V, cfg=cfg, local=False, today=date(2026, 11, 30), docno="○○조합 제2026-7호")
    lines = t.split("\n")
    assert lines[0] == "공정한 공공구매" and lines[1] == "○○협동조합"
    assert "수신  한국○○진흥원장(계약팀장)" in t
    pr = letter.parse_letter(t)
    assert pr["sign"] == "○○협동조합 이사장  [직인생략]"
    assert pr["foot"] == [
        "과장 홍길동    사무국장 김○○    전결 이사장 박○○",
        "협조자  회계팀장 이○○",
        "시행  ○○조합 제2026-7호(2026. 11. 30.)    접수",
        "우 04500 서울특별시 ○○구 ○○로 12 / www.example.org",
        "전화번호(02)123-4567 팩스번호(02)123-4568 / info@example.org / 공개",
    ]
    # 민간 발신: 결재 줄·접수란을 끌 수 있다
    p.write_text(FULL_TOML.replace('disclosure = "공개"', 'disclosure = "공개"\nshow_signers = false\nshow_receipt = false\ncooperators = []').replace('cooperators = ["회계팀장 이○○"]\n', ""))
    pr = letter.parse_letter(letter.build("R26BK00000001-000", V, cfg=config.load(p), local=False, today=date(2026, 11, 30)))
    assert pr["foot"][0] == "시행  (문서번호)(2026. 11. 30.)" and len(pr["foot"]) == 3


def _docx_paras(path):
    import docx

    d = docx.Document(str(path))
    return d, [p for p in d.paragraphs]


def _has_border(p, side):
    from docx.oxml.ns import qn

    b = p._p.pPr.find(qn("w:pBdr")) if p._p.pPr is not None else None
    return b is not None and b.find(qn(f"w:{side}")) is not None


def test_docx_structure(tmp_path):
    pytest.importorskip("docx")
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Mm

    p = tmp_path / "config.toml"
    p.write_text(FULL_TOML)
    t = letter.build("R26BK00000001-000", V, cfg=config.load(p), local=False, today=date(2026, 11, 30))
    out = tmp_path / "a.docx"
    assert letter.write_docx(t, out)
    d, ps = _docx_paras(out)
    sec = d.sections[0]
    assert (round(sec.page_width.mm), round(sec.page_height.mm)) == (210, 297)  # A4
    assert [round(x.mm) for x in (sec.top_margin, sec.left_margin, sec.right_margin, sec.bottom_margin)] == [20, 20, 20, 10]
    texts = [x.text for x in ps]
    org = ps[texts.index("○○협동조합")]
    assert org.alignment == WD_ALIGN_PARAGRAPH.CENTER and org.runs[0].bold
    title = next(x for x in ps if x.text.startswith("제목"))
    assert _has_border(title, "bottom") and title.runs[1].bold  # 두문·본문 구분선
    # 본문: 항목은 내어쓰기(첫 줄 음수), 가. 는 1. 보다 2타 오른쪽
    one = next(x for x in ps if x.text.startswith("1. "))
    ga = next(x for x in ps if x.text.startswith("가. "))
    assert one.paragraph_format.first_line_indent < 0
    assert ga.paragraph_format.left_indent - (ga.paragraph_format.left_indent + ga.paragraph_format.first_line_indent) > 0
    assert ga.paragraph_format.left_indent + ga.paragraph_format.first_line_indent == \
        one.paragraph_format.left_indent + one.paragraph_format.first_line_indent + Mm(0).emu + d.styles["Normal"].font.size.emu
    end = next(i for i, x in enumerate(texts) if x.endswith("  끝."))
    sign_i = next(i for i, x in enumerate(texts) if x.startswith("○○협동조합 이사장"))
    assert texts[end] == "2. 시방서.hwp 사본 1부.  끝." and end < sign_i and texts[end - 1].startswith("붙임  1. ")
    sign = ps[sign_i]
    assert sign.alignment == WD_ALIGN_PARAGRAPH.CENTER and sign.runs[0].bold
    seal = [r for r in sign.runs if r.text == "직인생략"][0]
    assert seal._r.rPr.find(qn("w:bdr")) is not None  # 직인생략 상자
    assert _has_border(ps[sign_i + 1], "bottom")  # 결문 위 굵은 선
    foot = texts[sign_i + 2:]
    assert foot[0] == "과장 홍길동\t사무국장 김○○\t전결 이사장 박○○"
    assert foot[2] == "시행  (문서번호)(2026. 11. 30.)\t접수"
    assert foot[-1].endswith("/ 공개") and _has_border(ps[-1], "bottom")
    assert "PAGE" in d.sections[0].footer._element.xml  # 쪽 번호
    fonts = d.styles["Normal"].element.rPr.rFonts
    assert fonts.get(qn("w:eastAsia")) == "맑은 고딕"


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
    assert "입찰공고 직접생산 관련 확인 및 시정 요청" in body and letter.LAW["brand"][1] in body
    # 붙임에는 실제로 복사한 파일만 적는다
    md = (d / "letter_agency.md").read_text()
    assert "붙임  1. 공고서.hwpx 사본 1부." in md and "2. 시방서.hwp 사본 1부.  끝." in md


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
    if not v:
        pytest.skip("탐지 결과 없음")
    with pytest.raises(ValueError, match="직접생산.*범위"):
        letter.write_letters("R26BK01863166-000", v, ("agency",), config.Config(), out_root=tmp_path)


def test_model_only_hit_citation():
    h = {"brand": "(모델단독)", "matched": "ZR310KCE", "models": ["ZR310KCE"], "model_only": True, "mandate": True,
         "equiv": False, "compat": False, "snippet": "압축기 ZR310KCE 사용", "source": "규격서.hwp"}
    assert letter.hit_tag(h) == "모델 지정 ZR310KCE"
    t = letter.build("R26BK00000001-000", {**V, "grade": "T", "hits": [h]}, cfg=config.Config(), local=False)
    assert "(모델 지정 ZR310KCE)" in t and "(모델단독)" not in t
    assert letter.hit_tag(V["hits"][0]) == "LG E-8007"


@pytest.mark.parametrize("agency,want", [
    ("서울특별시 도시기반시설본부", ("서울지방중소벤처기업청장", "성장지원과장")),
    ("강원특별자치도 강릉시", ("강원지방중소벤처기업청장", "지역정책과장")),
    ("전남광주통합특별시 나주시", ("광주전남지방중소벤처기업청장", "성장지원과장")),
    ("경상북도교육청", ("대구경북지방중소벤처기업청장", "성장지원과장")),
    ("세종특별자치시", ("대전세종지방중소벤처기업청장", "지역정책과장")),
    ("경기도 수원시", ("경기지방중소벤처기업청장", "성장지원과장")),
    ("충남대학교", None), ("한국환경공단", None), ("제주특별자치도 제주시", None),
    ("한국농어촌공사 충남지역본부 논산지사", ("충남지방중소벤처기업청장", "지역정책과장")),
    ("한국농어촌공사 경남지역본부 하동남해지사", ("경남지방중소벤처기업청장", "지역정책과장")),
    ("한국환경공단 부산울산경남환경본부", None), ("국립공원공단 팔공산국립공원동부사무소", None),
    ("국토교통부 서울지방국토관리청 수원국토관리사무소", ("경기지방중소벤처기업청장", "성장지원과장")),
    ("국토교통부 원주지방국토관리청", ("강원지방중소벤처기업청장", "지역정책과장"))])
def test_sme_office_by_agency_region(agency, want):
    assert letter.sme_office(agency) == want



def test_objection_window_and_filing_guide():
    v = {"grade": "M", "meta": {"presmptPrce": "60000000", "bidNtceDt": "20261201100000", "dminsttNm": "강원특별자치도 강릉시"},
         "institution": {"kind": "지방자치단체"}}
    ob = letter.objection(v, local=True)
    assert ob["ok"] and ob["know_days"] == 15 and ob["by"] == "2026-12-15"
    assert letter.objection({**v, "meta": {**v["meta"], "presmptPrce": "30000000"}}, local=False)["ok"] is False
    assert letter.objection({**v, "institution": {"kind": "공기업"}}, local=False)["basis"].startswith("공기업")
    g = "\n".join(letter.filing_guide(v, local=True))
    assert "문서24" in g and "이의신청" in g and "지방중기청" in g
