"""D-2: brands.toml 외부화, 오탐 방지 규칙, 모델 단독 지정(P). D-1: M 판정의 기관 유형 반영."""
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
