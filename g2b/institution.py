"""수요기관 유형 판정: 판로지원법 적용 대상(공공기관)인지, 국가계약·지방계약 중 어느 쪽인지.

판로지원법 제2조제2호의 '공공기관'
  가. 국가기관  나. 지방자치단체  다. 특별법 법인 중 시행령 제2조①(중기중앙회·농협중앙회·수협중앙회·산림조합중앙회·한국은행·대한상의)
  라. 공공기관운영법 제5조의 공기업·준정부기관·기타공공기관(시행령 제2조②)  마. 지방공사·지방공단
  바. 지방의료원  사. 시·도 교육청  아. 국립·공립 교육기관
따라서 사립대학(및 그 산학협력단), 민간기업, 사회복지법인·사단법인·조합 등은 적용 대상이 아니다.

판정 근거 우선순위
  1. meta["maagSe"]/meta["prcmMaagSeNm"](나라장터 공공/민간 구분, 수집 에이전트가 추가 예정)
  2. 기관명 규칙(아래 표). 근거가 약하면 public=None.
regime(계약 법령)은 상세 응답의 법령구분(lcrtTyNm: 국가계약법/지방계약법/자체기준)이 있으면 그것을,
없으면 기관 유형에서 추정한다. 기존 letter.is_local() 은 regime == "지방" 으로 대체한다.
"""
from __future__ import annotations

import json
import re

# (정규식, public, regime, kind) — 위에서부터 처음 맞는 것. 민간 규칙을 먼저 둔다(예: '울산광역시버스운송사업조합').
_KNOWN: list[tuple[str, bool | None, str | None, str, str]] = [
    # 이름에 (주)가 붙지만 공운법 공공기관인 곳(2026 지정 기준, 이름 기억 — alio.go.kr 로 재확인 권장)
    (r"한국수력원자력|한국(?:남동|남부|동서|서부|중부)발전|한전KDN|한전KPS|한국전력|강원랜드|한국지역난방공사|에스알\b|\(주\)?SR\b",
     True, "국가", "공공기관(공운법, 주식회사형)", "공운법 제5조 공기업·기타공공기관으로 지정된 주식회사"),
    (r"코스콤", False, "기타", "민간기업", "한국거래소 자회사, 공공기관 지정 해제(2015)·판로지원법 공공기관 아님"),
    (r"킨텍스", None, None, "지방출자법인", "경기도·고양시·KOTRA 출자 주식회사 — 판로지원법 적용 여부 불명"),
    (r"마창대교", False, "기타", "민간기업(민자사업자)", "민간투자사업 시행법인"),
]
_PRIVATE = [
    (r"사회복지법인|사회복지공동모금회", "사회복지법인", "사회복지법인은 판로지원법 제2조제2호 공공기관에 해당하지 않음"),
    (r"사단법인|재단법인|\(사\)|\(재\)|의료법인|학교법인", "비영리법인", "사단·재단·의료·학교법인은 판로지원법 공공기관 열거에 없음"),
    (r"(?:사업|운송사업|협동)?조합(?!\s*중앙회)", "조합", "조합(중앙회 제외)은 판로지원법 공공기관 아님"),
    (r"\(주\)|㈜|（주）|\(주）|주식회사|\(유\)|유한회사|㈜", "민간기업", "회사 형태(공공기관 지정 목록에 없는 이름)"),
]
# 국립·공립 대학(일부). 이름에 '국립'이 들어간 곳은 규칙으로 따로 잡는다.
NATIONAL_UNIV = (
    "서울대|부산대|경북대|전남대|전북대|충남대|충북대|강원대|제주대|경상국립대|부경대|창원대|공주대|군산대|금오공과대|"
    "목포대|순천대|안동대|한밭대|한국교원대|한국해양대|목포해양대|국립[가-힣]+대|한국체육대|한국방송통신대|서울과학기술대|"
    "한경국립대|국립한국교통대|한국교통대|국립한밭대|강릉원주대|인천대|서울시립대|경인교대|[가-힣]{2}교육대|한국과학기술원|"
    "광주과학기술원|대구경북과학기술원|울산과학기술원|과학기술연합대학원대"
)
_UNIV = re.compile(r"대학교|대학(?!원대)|대학원대학교|교육대|^(?:한국|광주|대구경북|울산)과학기술원")
_IUCF = re.compile(r"산학협력단|산학협력|기술지주")
_NATIONAL = re.compile(NATIONAL_UNIV)
_GIST = re.compile(r"한국과학기술원|광주과학기술원|대구경북과학기술원|울산과학기술원")

_LOCAL_GOV = re.compile(
    r"^(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충청|충북|충남|전라|전북|전남|경상|경북|경남|제주)"
    r"[가-힣]*(?:특별시|광역시|특별자치시|특별자치도|통합특별시|도)(?:\s|$)"
)
_LOCAL_EDU = re.compile(r"교육청|교육지원청|교육정보원|유아교육원")
_LOCAL_ENT = re.compile(r"도시공사|개발공사|도시개발공사|관광공사|시설관리공단|시설공단|도시관리공단|교통공사|물재생시설공단|환경공단(?!.*한국)|지방의료원|의료원$")
_LOCAL_HOSP = re.compile(r"(?:특별시|광역시|도)\s+[가-힣]*(?:시립|도립)?[가-힣]*병원")
_SCHOOL = re.compile(r"(?:초등|중|고등|특수|공업고등|기술부사관고등)학교$|학교$")
_STATE = re.compile(
    r"^(?:[가-힣]+(?<!본)부|[가-힣]+처|[가-힣]+청|[가-힣]+위원회)(?:\s|$)|국방부|방위사업청|조달청|상생조달처|경찰청|기상청|해양경찰|"
    r"국가유산청|국토교통부|해양수산부|국립(?!.*대학)(?!공원공단|암센터)[가-힣]+(?:원|관|소|박물관|센터)|"
    r"^제\d+(?:보병)?(?:사단|부대|여단|공병여단|비행단)|사령부|^국군|^육군|^해군|^공군|^해병|여단$|군수사령부|근무지원단|재정관리단"
)
_STATE_ENTITY = re.compile(
    r"^한국[가-힣A-Za-z]*(?:공사|공단|진흥원|연구원|기술원|재단|원|센터|의학원|보험공단|위원회)(?:\s|$)|"
    r"^국가철도공단|^국립공원공단|^국립암센터|^한국원자력|^동남권원자력의학원|^한국마사회|공단(?:\s|$)|"
    r"대학교병원|대학교치과병원|^한국[가-힣]+공사|부설\s*[가-힣]+연구소|진흥원(?:\s|$)"
)
_LCRT = {"국가계약법": "국가", "지방계약법": "지방", "자체기준": "기타"}


def _name(meta: dict, detail: dict | None) -> str:
    n = (meta or {}).get("dminsttNm") or (meta or {}).get("ntceInsttNm") or ""
    if not n and detail:
        n = ((detail.get("dmItemMap") or {}).get("dmstUntyGrpNm")) or ""
    n = re.sub(r"&#40;", "(", re.sub(r"&#41;", ")", n))
    return n.strip()


def detail_regime(detail: dict | None) -> str | None:
    """상세 응답의 법령구분(lcrtTyNm)·규격사전공개 제외 사유에서 계약 법령을 읽는다."""
    if not detail:
        return None
    s = json.dumps(detail, ensure_ascii=False)
    m = re.search(r'"lcrtTyNm":\s*"([^"]*)"', s)
    if m and m.group(1) in _LCRT:
        return _LCRT[m.group(1)]
    why = (detail.get("dmItemMap") or {}).get("bfSpecUndsRsnNm") or ""
    if why.startswith("[국가계약법]"):
        return "국가"
    if why.startswith("[지방계약법]"):
        return "지방"
    return None


def _by_name(name: str) -> tuple[bool | None, str | None, str, str]:
    """(public, regime, kind, reason) — 기관명만으로."""
    if not name:
        return None, None, "미상", "기관명 없음"
    if re.fullmatch(r"각\s*수요기관", name):
        return None, None, "다수 수요기관", "조달청 단가계약 등 수요기관 미특정"
    for rx, pub, reg, kind, why in _KNOWN:
        if re.search(rx, name):
            return pub, reg, kind, why
    # 대학: 산학협력단·대학 본부·사립/국립 구분
    if _UNIV.search(name) and not re.search(r"병원", name):
        national = bool(_NATIONAL.search(name)) or name.startswith("국립")
        if _IUCF.search(name):
            if national:
                return None, None, "국립대 산학협력단", "국립대학 산학협력단은 별도 법인 — 판로지원법 '국립 교육기관' 해당 여부 불명확"
            return False, "기타", "사립대 산학협력단", "사립대학 산학협력단 — 판로지원법 공공기관 아님"
        if _GIST.search(name):
            return None, "국가", "과학기술원", "특별법 법인(과학기술원) — 공운법 공공기관 지정 여부 확인 필요"
        if national:
            reg = "지방" if re.search(r"시립|도립", name) else "국가"
            return True, reg, "국립·공립 대학", "판로지원법 제2조제2호아목(국립·공립 교육기관)"
        return False, "기타", "사립대학", "사립대학 — 판로지원법 공공기관 아님(국립·공립 교육기관만 해당)"
    for rx, kind, why in _PRIVATE:
        if re.search(rx, name):
            return False, "기타", kind, why
    if _LOCAL_EDU.search(name) or (_SCHOOL.search(name) and _LOCAL_GOV.search(name)):
        return True, "지방", "교육청·공립학교", "판로지원법 제2조제2호사목·아목"
    if _LOCAL_ENT.search(name) and not name.startswith("한국"):
        return True, "지방", "지방공기업·지방의료원", "판로지원법 제2조제2호마목·바목(이름 추정)"
    if _LOCAL_HOSP.search(name):
        return True, "지방", "지자체 소속 병원", "지방자치단체 소속기관(이름 추정)"
    if _STATE.search(name):
        return True, "국가", "국가기관", "판로지원법 제2조제2호가목(중앙관서·소속기관·군부대)"
    if _LOCAL_GOV.search(name) or re.search(r"(?:시|군|구)(?:\s|$)", name):
        return True, "지방", "지방자치단체", "판로지원법 제2조제2호나목"
    if _STATE_ENTITY.search(name):
        return True, "국가", "공공기관(공운법, 이름 추정)", "판로지원법 제2조제2호라목 — 공운법 공공기관으로 보이는 이름(지정 목록 대조 필요)"
    return None, None, "미상", "기관명 규칙으로 판정 불가"


def classify(meta: dict, detail: dict | None = None) -> dict:
    """{"public": True|False|None, "regime": "국가"|"지방"|"기타"|None, "kind": str, "reason": str}

    meta: notices.jsonl 한 줄. maagSe(공공/민간)·upperInstCd·dminsttCd 가 있으면 우선 쓴다.
    detail: data/detail/<id>.json (있으면 계약 법령 판정에 사용).
    """
    meta = meta or {}
    name = _name(meta, detail)
    public, regime, kind, reason = _by_name(name)
    reasons = [f"[{name}] {reason}"]
    se = (meta.get("maagSe") or meta.get("prcmMaagSeNm") or "").strip()
    if se in ("민간", "민간기관"):
        if public is True:
            reasons.append("나라장터 구분 '민간'이 기관명 판정(공공)과 다름 — 나라장터 구분을 따름")
        public, kind = False, kind if public is False else "민간(나라장터 구분)"
        reasons.append("나라장터 기관 구분: 민간")
    elif se in ("공공", "공공기관"):
        if public is False:
            reasons.append("나라장터 구분 '공공'이 기관명 판정(민간)과 다름 — 확인 필요")
            public = None
        elif public is None:
            public = True
            reasons.append("나라장터 기관 구분: 공공")
        else:
            reasons.append("나라장터 기관 구분: 공공")
    dreg = detail_regime(detail)
    if dreg:
        if regime and dreg != regime and public is not False:
            reasons.append(f"상세 법령구분 '{dreg}'(기관명 추정 '{regime}'과 다름) — 상세를 따름")
        elif public is not False:
            reasons.append(f"상세 법령구분: {dreg}")
        regime = dreg if public is not False else "기타"
        if dreg == "기타" and public is None:
            reasons.append("법령구분 '자체기준' — 공공기관이 아닐 가능성")
    return {"public": public, "regime": regime, "kind": kind, "reason": "; ".join(reasons)}


def is_local(meta_or_name, detail: dict | None = None) -> bool:
    """letter.is_local() 대체: 지방계약법 적용으로 보이는지."""
    meta = {"dminsttNm": meta_or_name} if isinstance(meta_or_name, str) else meta_or_name
    return classify(meta, detail)["regime"] == "지방"
