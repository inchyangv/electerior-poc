import io
import zipfile
from pathlib import Path

from g2b import detect, extract
from g2b.cases import evidence_keys, judge

FX = Path(__file__).parent / "fixtures"


def test_hwp_text_and_table():
    r = extract.extract_file(FX / "sample-5017.hwp")
    assert r.kind == "hwp" and not r.error
    assert "본문 내용입니다" in r.text and "A0" in r.text


def test_hwp_distribution_document_is_decrypted():
    r = extract.extract_file(FX / "viewtext.hwp")
    assert "배포 문서 예제" in r.text


def test_hwp_password_reports_error():
    r = extract.extract_file(FX / "password-12345.hwp")
    # 아무 오류(예: olefile 미설치)가 아니라 '암호'로 인한 실패여야 한다(감사 28)
    assert r.kind == "hwp" and "암호" in r.error and not r.text


def test_hwpx():
    assert "머리말 테스트" in extract.extract_file(FX / "HeaderFooter.hwpx").text
    assert extract.extract_file(FX / "SimpleTable.hwpx").text.split() == ["1", "2", "3", "5", "4"]


def test_zip_recursion_and_korean_names():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("규격서.txt", "삼성 모니터")
        z.write(FX / "viewtext.hwp", "공고문.hwp")
    r = extract.extract_bytes(buf.getvalue(), "첨부.zip")
    assert {c.name for c in r.children} == {"규격서.txt", "공고문.hwp"}
    assert "배포 문서 예제" in r.all_text() and "삼성 모니터" in r.all_text()


def g(text, title=""):
    return detect.analyze([("규격서.hwp", text)], title=title)


def test_grade_a_brand_model_in_direct_production_notice():
    f = g("직접생산확인증명서 소지 업체만 참가. 규격: 삼성전자 LH55QMCEBGCXKR 55인치 10대")
    assert f.grade == "A" and f.hits[0].models == ["LH55QMCEBGCXKR"]


def test_grade_b_when_equivalent_allowed():
    assert g("직접생산확인증명서 제출. 모니터: LG전자 27UP850N 또는 동등 이상 제품").grade == "B"
    assert g("제조물품으로 제한. 모델명은 참고용이며 동등 이상 인정. 삼성 LS27A600 1대").grade == "B"


def test_grade_t_forced_brand_without_restriction():
    assert g("반드시 LG에서 개발된 분지관 세트를 사용해야 한다").grade == "T"


def test_no_false_positive():
    assert g("제조물품으로 제한. 실외기 5HP 2대, 4HP EA 1").grade == "-"  # 마력
    # 마력 'HP'는 브랜드가 아니다. 압축기 모델 단독 지정은 D-2에서 P 등급 후보로 잡는다.
    f = g("제조물품으로 제한. GHP HP 30 x 4, 압축기 20HP(ZR310KCE)")
    assert f.grade == "P" and f.brands == [] and [h.matched for h in f.model_hits] == ["ZR310KCE"]
    assert g("직접생산확인증명서. [Dell] P2426H 1EA. 본 규격서의 동등규격 이상으로 납품해야 함.").grade == "B"
    # HP 는 제품군 이름이 뒤따를 때만 브랜드. 모델 번호(2자리 이상 숫자)가 없어 C(브랜드 언급)다(감사 28: 넓은 허용 제거)
    f = g("직접생산확인증명서 제출. HP ProDesk 400 G9 20대")
    assert f.grade == "C" and f.brands == ["HP"]
    assert g("직접생산확인증명서 필요. 설치 장소: N24 LG이노베이션홀 1106호").grade == "-"  # 건물명
    assert g("직접생산확인증명서 필수. 삼성전자 등 대기업 계열사는 참여 제한. 삼성동 100, KS C 8305").grade == "-"
    # 직접생산 "해당없음" 이면 A 가 아니다. 다만 완제품 하나를 상표+모델로만 적었으므로 S(단일 지정) 후보
    assert g("직접생산확인: 해당없음. 삼성전자 QN85QN90 TV 1대").grade == "S"
    assert g("직접생산확인증명서. 삼성전자 LS22D402 모니터", title="우수조달물품(2022208) 제3자단가계약").grade == "-"


def test_direct_production_phrase_in_boilerplate_doc_is_ignored():
    f = detect.analyze([("종합쇼핑몰 운영규정.hwpx", "직접생산확인기준 위반 시"), ("규격서.hwp", "삼성전자 LS22D402 1대")])
    assert f.grade == "-"


def test_verify_judgement():
    v = {"hits": [{"models": ["32U701B"], "mandate": False, "snippet": "", "matched": "LG"}]}
    case = {"evidence": evidence_keys(v)}
    assert judge(case, "000", [{"order": "000", "kind": "등록공고"}], None) == "미수정"
    assert judge(case, "000", [{"order": "001", "kind": "변경공고"}], "모니터 32형 UHD급") == "정정됨(문구 삭제)"
    assert judge(case, "000", [{"order": "001", "kind": "변경공고"}], "LG 32U701B 또는 동급") == "정정됨(문구 유지)"
    assert judge(case, "000", [{"order": "001", "kind": "취소공고"}], None) == "취소됨"
    assert judge(case, "000", [], None) == "확인불가"
