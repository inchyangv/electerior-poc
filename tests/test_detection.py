"""D-2: brands.toml 외부화, 오탐 방지 규칙, 모델 단독 지정(P). D-1: M 판정의 기관 유형 반영."""
import pytest

from g2b import detect


def g(text, title="", src="규격서.hwp"):
    return detect.analyze([(src, text)], title=title)


def test_brands_loaded_from_toml():
    rules = detect.load_rules()
    assert {"삼성", "LG", "HP", "Canon"} <= set(rules["brands"])
    assert detect.BRAND_RE["LG"].search("LG전자")
    assert "{KO}" not in detect.BRANDS["삼성"]


def test_horsepower_is_not_hp_brand():
    assert g("제조물품으로 제한. 실외기 5HP 2대, 4HP EA 1, 30HP").grade == "-"
    assert g("직접생산확인증명서 제출. HP ProDesk 400 G9 20대").brands == ["HP"]


def test_building_and_address_are_not_brands():
    assert g("직접생산확인증명서 필요. 설치 장소: N24 LG이노베이션홀 1106호").grade == "-"
    assert g("직접생산확인증명서 필수. 서울 강남구 삼성동 100, 삼성로 12").grade == "-"


def test_canon_as_music_title_is_not_brand():
    t = "직접생산확인증명서 소지. 차임 곡목: 즐거운나의집 - 15초, 캐논 - 14초, Endchime - 03초"
    assert g(t).grade == "-"
    assert g("직접생산확인증명서. 캐논 EOS R5 카메라 1대 납품").brands == ["Canon"]


def test_model_only_designation_is_p():
    f = g("직접생산확인증명서 제출. 압축기 형식 밀폐스크롤, 전동기 20HP(ZR310KCE) / 10HP(ZR190KCE)")
    assert f.grade == "P" and f.brands == []
    assert {h.matched for h in f.model_hits} == {"ZR310KCE", "ZR190KCE"}


def test_model_only_ignored_without_restriction_or_with_equiv_or_units():
    assert g("압축기 20HP(ZR310KCE)").grade == "-"  # 직접생산·제조 제한 없음
    assert g("직접생산확인증명서. 모델명: IG75AN 또는 동등 이상").grade == "-"
    assert g("직접생산확인증명서. 정격 30HP(AC380V), 모델: R26BK01843814").grade == "-"


def test_model_with_brand_stays_brand_hit_not_p():
    f = g("직접생산확인증명서 소지. 모델명: LS27A600 삼성전자 모니터")
    assert f.grade == "A" and not f.model_hits


def test_p_does_not_override_brand_grades():
    f = g("직접생산확인증명서. 삼성전자 모니터 또는 동등 이상. 압축기 20HP(ZR310KCE)")
    assert f.grade == "B"


def test_skip_title_also_blocks_p():
    assert g("직접생산확인. 모델명: IG75AN", title="우수조달물품(2022063) 제3자단가계약").grade == "-"


def _m(inst, body="가" * 6000, price=50_000_000, title="전자칠판 구매"):
    f = detect.Finding()
    return detect.m_candidate(f, ["인터랙티브화이트보드(4411191101)"], price, body, title, inst)


def test_m_candidate_excludes_non_public_institutions():
    ok, why = _m({"public": False, "kind": "사립대 산학협력단", "reason": "사립"})
    assert not ok and "적용 대상 아님" in why and "사립대" in why
    assert _m({"public": True, "kind": "국가기관", "reason": ""})[0]
    ok, why = _m({"public": None, "kind": "미상", "reason": ""})
    assert ok and "확인 필요" in why
    assert _m(None)[0]  # 기관 정보 없이도 기존 규칙대로


def test_m_candidate_keeps_existing_exceptions():
    assert not _m(None, price=9_000_000)[0]
    assert not _m(None, body="짧음")[0]
    assert not _m(None, body="우수제품 " + "가" * 6000)[0]
    assert not _m(None, title="(재공고) 전자칠판")[0]


# ---------------------------------------------------------------- 정밀도 고도화: 문서 종류·문장 역할·신뢰도


def test_classify_doc_types():
    assert detect.classify_doc("공고명", "x") == "title"
    assert detect.classify_doc("우수조달물품 지정·관리 규정.hwp", "제1조(목적) …") == "regulation"
    assert detect.classify_doc("붙임.hwp", "제1조(목적) 이 규정은\n" + "\n".join(f"제{i}조(항목) 내용" for i in range(2, 12))) == "regulation"
    assert detect.classify_doc("2. 내역서.xlsx", "품명 규격 단가 금액") == "boq"
    assert detect.classify_doc("규격서.hwp", "모니터 사양") == "spec"
    assert detect.classify_doc("사전규격/규격서.hwp", "모니터 사양") == "outside"
    rows = "품명 모델명 자재소요량 제조사 원산지\n" + "\n".join(f"모니터 LS22D402 EA {i} 삼성전자 베트남" for i in range(1, 5))
    assert detect.classify_doc("붙임3.hwpx", rows) == "component_list"


def roles(text, agency="", src="규격서.hwp"):
    f = detect.analyze([(src, "직접생산확인증명서 소지 업체. " + text)], agency=agency)
    return f, {(h.brand, h.role) for h in f.hits}


def test_component_maker_column_is_not_requirement():
    f, r = roles("액정모니터 LS22D402 54.6cm EA 1 삼성전자 베트남 영상정보디스플레이장치 VH55C-R EA 1 삼성전자 한국")
    assert r == {("삼성", "component_maker")} and f.grade == "C"


def test_multi_brand_enumeration_is_not_requirement():
    f, r = roles("실외기는 엘지/삼성 제품과 연결 가능할 것.")
    assert {x[1] for x in r} == {"multi_brand"} and f.grade == "C"
    f, r = roles("카메라 프로토콜: Sony / Panasonic / Hanwha / Dahua 등 지원")
    assert {x[1] for x in r} == {"multi_brand"} and f.grade == "C"


def test_maker_list_table_and_subcomponent_and_price_source():
    f, r = roles("Manufacturer        Primer        Finish\nJS CHEM Corporation   SP 1337W   SP 3334G\n"
                 "KCC Corp.        EP 170        EH 6270\nSKS Paint Co., LTD.   STARCOAT 235\n")
    assert r == {("KCC", "maker_list")} and f.grade == "C"
    # 품목 한 줄짜리 표의 '제조사' 열은 승인 목록이 아니라 지정이다(holdout_a R26BK01862140 유형)
    f, r = roles("설치장소 수량 품명 제조사, 모델명\n창업보육센터 1 노트북 LG, 17ZD90U-GX56K 1 1층 행정실\n")
    assert r == {("LG", "requirement")}
    f, r = roles("이미지센서 : 1/1.8 inch Sony 6MP Image Sensor")
    assert r == {("Sony", "subcomponent")}
    f, r = roles("품명 규격 단위 수량 물가자료 유통물가 엘지전자 조달/기타 적용단가 금액")
    assert r == {("LG", "price_source")}


def test_issuer_own_name_is_not_brand_designation():
    f, r = roles("발주자 사업주인 ㈜KCC글라스를 의미한다.", agency="주식회사 케이씨씨글라스 전의공장")
    assert r == {("KCC", "issuer")} and f.grade == "-"


def test_example_wording_is_not_requirement_but_equiv_is_not_example():
    f, r = roles("모니터는 예시) LG 27UP850N 수준")
    assert r == {("LG", "example")}
    f, r = roles("모니터: LG전자 27UP850N 또는 동등 이상 제품")
    assert r == {("LG", "requirement")} and f.grade == "B"


def test_regulation_document_mentions_do_not_make_a():
    reg = "제1조(목적) 이 규정은\n" + "\n".join(f"제{i}조(항목) 삼성전자 LS22D402 제품을 사용" for i in range(2, 12))
    f = detect.analyze([("공고서.hwp", "직접생산확인증명서 소지 업체"), ("붙임 운영규정.hwp", reg)])
    assert f.grade == "C" and all(h.role == "reference_doc" for h in f.hits)


def test_confidence_fields():
    # 구매 품목(모니터)과 상표·모델이 같은 행에서 연결되고 반대 신호가 없을 때만 high
    f = detect.analyze([("입찰공고서.hwpx", "직접생산확인증명서[액정모니터]를 소지한 자"),
                        ("구매규격서.hwp", "모니터 삼성전자 LS27A600 10대 납품"),
                        ("내역서.xlsx", "모니터 삼성전자 LS27A600 10 대")], title="액정모니터 구매")
    assert f.grade == "A" and f.confidence == "high" and f.confidence_score >= 0.8, (f.reasons, f.counter_signals)
    assert any("모델" in r for r in f.reasons) and f.counter_signals == []
    # 부품 규격 인용(구매 품목과 연결 안 됨)은 A 라도 high 가 아니다(dev R26BK01744198 유형)
    f = detect.analyze([("입찰공고서.hwpx", "직접생산확인증명서[공기조화기]를 소지한 자"),
                        ("시방서.hwp", "접속강도는 LG전자 규격 LG(68)- E-8007에 준하여 제작한다."),
                        ("구매규격서.hwp", "발거력은 LG전자 규격 LG(68)- E-8007에 준하여 제작한다.")], title="공기조화기 구매")
    assert f.grade == "A" and f.confidence == "medium" and any("연결되지 않음" in c for c in f.counter_signals)
    # 재공고는 high 금지
    f = detect.analyze([("입찰공고서.hwpx", "직접생산확인증명서[액정모니터]를 소지한 자"),
                        ("구매규격서.hwp", "모니터 삼성전자 LS27A600 10대 납품")], title="(재공고) 액정모니터 구매")
    assert f.confidence != "high"
    f = detect.analyze([("규격서.hwp", "직접생산확인증명서. LG전자 27UP850N 1대"), ("특기사항.hwp", "모델명은 참고용이며 동등 이상 인정")])
    assert f.grade == "B" and f.confidence == "low"
    f = detect.analyze([("사전규격/규격서.hwp", "직접생산확인증명서. 삼성전자 LS27A600 1대")])
    assert f.grade == "A" and f.confidence != "high" and any("사전규격" in c for c in f.counter_signals)
    f = detect.analyze([("규격서.hwp", "직접생산확인증명서. 기존 설비와 호환되는 삼성전자 LS27A600 1대")])
    assert f.confidence != "high"
    assert detect.analyze([("규격서.hwp", "아무 내용 없음")]).confidence == "low"


def test_m_candidate_sme_only_and_other_priority_purchases():
    sme = "입찰참가자격: 판로지원법 시행령 제2조의2에 따른 소기업 또는 소상공인인 업체이어야 합니다. " + "가" * 6000
    ok, why = _m({"public": True, "kind": "국가기관", "reason": ""}, body=sme)
    assert not ok and "소기업" in why
    for w in ("수의계약 사유: 중증 장애인 생산품 우선구매 특별법 제7조", "수의계약 사유: 생산자가 1인인 경우", "중소기업자간 경쟁 입찰계약 예외 사유서"):
        assert not _m({"public": True, "kind": "국가기관", "reason": ""}, body=w + " " + "가" * 6000)[0], w


# ---------------------------------------------------------------- S(단일 지정)


def S(docs, title=""):
    return detect.analyze(docs, title=title)


def test_s_single_brand_model_in_spec():
    f = S([("구매물품사양서.hwp", "[구매물품 세부사양서]\n항  목\n 세 부 규 격\n수량\n모니터\nDELL S2725QC\n68.5cm(27인치)/4K UHD")])
    assert f.grade == "S" and f.confidence == "medium" and f.confidence_score <= 0.7
    assert any("상표·모델로만" in r for r in f.reasons) and any("최대 medium" in c for c in f.counter_signals)


def test_s_product_from_title_when_spec_has_single_item():
    f = S([("한난물자규격서.hwp", "2. 품명 및 수량 (규격) 순번 품 명 규 격 단위 수량 1 엡손 EB-L895U 밝기 : 기본 8000")],
          title="판교지사 강당 빔프로젝터 교체 구매")
    assert f.grade == "S"


def test_s_not_for_components_equiv_bom_or_reference():
    # 조립PC 부품(메모리·SSD) 상표
    assert S([("사양서.hwp", "조립PC 메모리 삼성전자 DDR5-5600 (16GB) * 2EA SSD 삼성전자 990 PRO M.2 NVMe")]).grade != "S"
    # 공고문 어디든 동등 이상 확약
    assert S([("규격서.pdf", "전자칠판 대 3 LG 105인치 전자칠판 105TR5 (이동형)"),
              ("입찰공고문.hwp", "당사는 귀 기관이 제시한 규격과 동등하거나 그 이상의 성능 및 품질을 가진 물품을 납품")]).grade != "S"
    # 참고 모델
    assert S([("규격서.hwp", "모니터 LG 27UP850N (참고 모델)")]).grade != "S"
    # 브랜드가 많은 부품 명세(BOM)
    bom = "모니터 LG 27UP850N, 노트북 삼성 NT950XGQ, 프린터 Canon LBP6030, 태블릿 Apple A2696"
    assert S([("규격서.hwp", bom)]).grade != "S"
    # 강제 표현이 있으면 S 가 아니라 T
    assert S([("시방서.hwp", "반드시 LG에서 개발된 분지관 세트를 사용해야 한다")]).grade == "T"


def test_s_in_title():
    t = "노트북컴퓨터-lg전자 2024 그램17 17ZD90SU-GXF6K"
    f = S([("입찰공고.pdf", "입찰 공고"), ("공고명", t)], title=t)  # cli·evalset 은 공고명을 문서로 덧붙인다
    assert f.grade == "S"


def test_s_does_not_override_a():
    f = S([("규격서.hwp", "직접생산확인증명서 소지 업체. 모니터 삼성전자 LS27A600 10대")])
    assert f.grade == "A"



def test_day1_target_equipment_and_regulation_list_are_not_a():
    """day1 R26BK01864422: 부착대상 기존 설비 표 + 적용 규정 목록 → A 가 아니어야 한다."""
    notice = ("8. 관련 규정\n◦지방자치단체 입찰 및 계약집행기준\n◦중소기업자간경쟁제품 중 물품의 구매에 관한 이행능력심사 세부기준\n"
              "◦지방자치단체를 당사자로 하는 계약에 관한 법률 시행령")
    spec = ("4) 구매 및 설치내역 품명 부착대상 가스열펌프(GHP) 규격 수량(대) 제조사 모델명(제품명칭) 엔진모델명\n"
            "가스열펌프(GHP) 대기오염 저감장치 LG전자 GPUW300C2S.AKM D4BB 1 GPUW280C2S.AKM D4BB 4")
    f = detect.analyze([("재공고문.hwpx", notice), ("과업지시서.hwpx", spec)],
                       title="가스열펌프(GHP) 대기오염물질 저감장치 설치 견적제출 안내 재공고")
    assert f.grade not in ("A", "T", "S") and not f.direct_prod
    assert {h.role for h in f.hits if h.brand == "LG"} == {"target_equipment"}


def test_closed_brand_list_with_mandate_is_t():
    f = detect.analyze([("주요자재목록.hwpx", "다. 오버헤드모니터는 42\" 이상의 LED 삼성 또는 LG제품으로 사용한다.")], title="볼링장비 구매 설치")
    assert f.grade == "T"
    assert detect.analyze([("규격서.hwp", "모니터는 삼성, LG 등 동등 이상 제품으로 사용한다")]).grade != "T"


def test_service_title_makes_brand_target_equipment():
    f = detect.analyze([("규격서.hwp", "직접생산확인증명서 소지. 냉난방기 삼성전자 AM080HCVHHH1 세척")], title="냉난방기 유지보수 및 세척")
    assert f.grade == "C" and {h.role for h in f.hits} == {"target_equipment"}


# ---------------------------------------------------------------- 감사 12: 강제 표현의 부정


@pytest.mark.parametrize("text", [
    "모니터는 삼성전자 LS27A600 제품으로 한정하지 않는다.",
    "모니터: 반드시 삼성전자 LS27A600 제품을 사용할 필요가 없다.",
    "모니터는 삼성전자 LS27A600 제품에 한하지 아니한다.",
    "특정 상표를 지정하지 아니한다. 모니터 LG전자 27UP850N 제품을 사용",
])
def test_negated_mandate_is_not_t_or_high(text):
    f = detect.analyze([("규격서.hwp", text), ("공고명", "모니터 구매")], title="모니터 구매")
    assert f.grade != "T" and f.confidence != "high", (f.grade, f.confidence)
    assert not any(h.mandate for h in f.hits)


def test_positive_mandate_still_t():
    f = detect.analyze([("규격서.hwp", "모니터는 반드시 삼성전자 LS27A600 제품을 사용하여야 한다.")], title="모니터 구매")
    assert f.grade == "T"


def test_prespec_adjust_promotes_named_product_without_model():
    f = detect.analyze([("규격서.hwpx", "2. 규 격 ❍ 제품명 : DJI Terra 교육용(Education) 버전 ❍ 라이선스 : 영구")], title="실습 기자재")
    assert f.grade in ("-", "C")
    f = detect.prespec_adjust(f, ["교육훈련장비(6010999901)"])
    assert f.grade == "S" and f.confidence == "low" and any("사전규격" in r for r in f.reasons)
    g = detect.analyze([("규격서.hwpx", "제품명 : DJI Terra 또는 동등 이상")])
    assert detect.prespec_adjust(g).grade != "S"


def test_equiv_variants_from_blind_check():
    # codex 대조에서 드러난 표현: '동급사양이상제품 허용', '동등하거나 그 이상'
    f = detect.analyze([("구매규격서.pdf", "1. 노트북 / LG, 17ZD90U-GX56K\n본 입찰은 동급사양이상제품 허용 대상입니다.")], title="노트북 1대 구입")
    assert f.grade != "S"
    assert detect.EQUIV.search("규격과 동등하거나 그 이상으로 제안")
