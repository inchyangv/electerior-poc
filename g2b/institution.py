"""수요기관 유형 판정: 판로지원법 적용 대상(공공기관)인지, 국가계약·지방계약 중 어느 쪽인지.

판로지원법 제2조제2호의 '공공기관'(data/law/판로지원법.txt 원문)
  가. 국가기관(국가재정법 제6조의 독립기관·중앙관서)  나. 지방자치단체(특별시·통합특별시·광역시·특별자치시·도·특별자치도·시·군·구)
  다. 특별법 법인 중 시행령 제2조①(중기중앙회·농협중앙회·수협중앙회·산림조합중앙회·한국은행·대한상의)
  라. 공공기관운영법 제5조의 공기업·준정부기관·기타공공기관(시행령 제2조②)  마. 지방공기업법의 지방공사·지방공단
  바. 지방의료원  사. 시·도 교육청  아. 국립·공립 교육기관
지방 출자·출연기관, 사립대학(및 산학협력단), 민간기업, 사회복지법인·시설, 공운법 지정이 해제된 연구기관 등은 열거에 없다.

판정 근거(우선순위, reason 에 출처를 구분해 남긴다)
  1. [공식 목록] g2b/refdata/public_institutions.json — 알리오 공공기관 지정 현황, 클린아이 지방공기업·출자출연기관 현황,
     대학알리미 설립구분, 법정동코드 시도·시군구 명칭, 판로지원법 시행령 제2조① 열거. (scripts/fetch_public_institutions.py 로 갱신)
  2. [나라장터 소관구분] notices.jsonl 의 instType(소110001 국가기관 … 소110010 지자체 출자출연기관)
  3. [이름 규칙] 목록·소관구분으로 정하지 못한 것 — reason 에 '추정'을 남긴다(send.py 는 '추정'을 보류 사유로 쓴다).
maagSe(prcmMaagSeNm)는 '공공조달 공고 vs 민간 이용 공고' 구분이라 기관 판정에 쓰지 않는다.
regime(계약 법령)은 상세 응답의 법령구분(lcrtTyNm)이 있으면 그것을, 없으면 기관 유형에서 정한다.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

# (정규식, public, regime, kind) — 위에서부터 처음 맞는 것. 민간 규칙을 먼저 둔다(예: '울산광역시버스운송사업조합').
_KNOWN: list[tuple[str, bool | None, str | None, str, str]] = [
    (r"마창대교", False, "기타", "민간기업(민자사업자)", "민간투자사업 시행법인"),
]
_PRIVATE = [
    (r"사회복지법인|사회복지공동모금회", "사회복지법인", "사회복지법인은 판로지원법 제2조제2호 공공기관에 해당하지 않음"),
    (r"복지관|복지재단|복지센터|요양원|요양센터|어린이집|지역아동센터|자활센터", "사회복지시설",
     "사회복지시설(대부분 사회복지법인 등이 운영·위탁 운영) — 판로지원법 공공기관 열거에 없음"),
    (r"사단법인|재단법인|\(사\)|\(재\)|의료법인|학교법인", "비영리법인", "사단·재단·의료·학교법인은 판로지원법 공공기관 열거에 없음"),
    (r"(?:사업|운송사업|협동)?조합(?!\s*중앙회)", "조합", "조합(중앙회 제외)은 판로지원법 공공기관 아님"),
    (r"\(주\)|㈜|（주）|\(주）|주식회사|\(유\)|유한회사|㈜", "민간기업", "회사 형태(공공기관 지정 목록에 없는 이름)"),
]
# 국립·공립 대학(일부). 이름에 '국립'이 들어간 곳은 규칙으로 따로 잡는다.
NATIONAL_UNIV = (
    "서울대|부산대|경북대|전남대|전북대|충남대|충북대|강원대|제주대|경상국립대|부경대|창원대|공주대|군산대|금오공과대|"
    "목포대|순천대|안동대|한밭대|한국교원대|한국해양대|목포해양대|국립[가-힣]+대|한국체육대|한국방송통신대|서울과학기술대|"
    "한경국립대|국립한국교통대|한국교통대|국립한밭대|강릉원주대|인천대|서울시립대|경인교대|[가-힣]{2}교육대|한국과학기술원|"
    "광주과학기술원|대구경북과학기술원|울산과학기술원|과학기술연합대학원대|"
    "도립[가-힣]{0,4}대"  # 충북도립대·경남도립거창대 등 도립(공립) 대학 — 사립으로 떨어지던 버그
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
            return False, "기타", "과학기술원", "특별법 법인(과학기술원) — 판로지원법 시행령 제2조제1항 열거·공운법 지정 목록에 없음"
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


# ---------------------------------------------------------------- 공식 목록

REFDATA = Path(__file__).with_name("refdata") / "public_institutions.json"
_STRIP = re.compile(r"\(주\)|㈜|（주）|\(주）|주식회사|\(재\)|재단법인|\(사\)|사단법인|\(유\)|유한회사|\(재단\)|[\s·ㆍ.,\-()（）\[\]]")
_SUBUNIT = re.compile(r"(?:지역)?본부$|지사$|사업소$|사업처$|지점$|분원$|캠퍼스$")


def norm(name: str) -> str:
    """비교용 이름: 법인 형태 표기(㈜·(주)·주식회사·재단법인 등)·공백·문장부호 제거."""
    return _STRIP.sub("", name or "")


_REGION_SHORT = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천", "광주광역시": "광주", "대전광역시": "대전",
    "울산광역시": "울산", "세종특별자치시": "세종", "경기도": "경기", "강원특별자치도": "강원", "강원도": "강원", "충청북도": "충북",
    "충청남도": "충남", "전북특별자치도": "전북", "전라북도": "전북", "전라남도": "전남", "경상북도": "경북", "경상남도": "경남",
    "제주특별자치도": "제주", "전남광주통합특별시": "전남광주",
}


def _region_aliases(n: str) -> set[str]:
    """지방 기관명의 시도 표기 변형(예: 강원특별자치도개발공사 ↔ 강원개발공사)."""
    out = {n}
    for full, short in _REGION_SHORT.items():
        if n.startswith(full):
            out.add(short + n[len(full):])
    return out


@lru_cache(maxsize=1)
def _lists() -> dict:
    """{정규화 이름: (분류, 원래 이름, 세부유형, 출처 설명)}, 시도·시군구 집합, 메타."""
    if not REFDATA.exists():
        return {"names": {}, "sido": set(), "sigungu": set(), "meta": {}}
    d = json.loads(REFDATA.read_text())
    L = d.get("lists", {})
    names: dict[str, tuple] = {}

    def src(key):
        x = L.get(key) or {}
        return f"{x.get('dataset') or x.get('source', '')} {x.get('as_of', '')}".strip()

    for n in (L.get("law") or {}).get("items", []):
        names[norm(n)] = ("law", n, "시행령 제2조① 열거 특별법 법인", "판로지원법 시행령 제2조제1항")
    for it in (L.get("alio") or {}).get("items", []):
        names[norm(it["name"])] = ("alio", it["name"], it["type"], f"알리오 공공기관 지정 현황({(L['alio'].get('as_of'))})")
    for it in (L.get("local_enterprises") or {}).get("items", []):
        v = ("local_ent", it["name"], f"지방{it['type']}", f"클린아이 지방공기업 설립현황({L['local_enterprises'].get('as_of')})")
        for k in _region_aliases(norm(it["name"])):
            names.setdefault(k, v)
    for it in (L.get("local_invested") or {}).get("items", []):
        v = ("local_inv", it["name"], it["type"], f"클린아이 지방출자출연기관 현황({L['local_invested'].get('as_of')})")
        for k in _region_aliases(norm(it["name"])):
            names.setdefault(k, v)
    for it in (L.get("univ") or {}).get("items", []):
        base = re.sub(r"\(.*?\)$", "", it["name"])
        for k in {norm(it["name"]), norm(base)}:
            names.setdefault(k, ("univ", base, it["founding"], f"대학알리미 설립구분({L['univ'].get('as_of')})"))
    bjd = L.get("bjd") or {}
    return {"names": names, "sido": set(bjd.get("sido", [])), "sigungu": set(bjd.get("sigungu", [])),
            "meta": {"bjd": f"법정동코드 목록({bjd.get('as_of', '')})"}, "src": src}


# 목록 이름 뒤에 붙어도 같은 기관의 하위 조직으로 보는 꼬리(감사 11 이후 엄격화: 이것만 허용)
_SUBUNIT_TOKEN = re.compile(
    r"(?:지사|(?:지역)?본부|사업소|사업처|사업단|지점|분원|분소|캠퍼스|발전소|발전본부|원자력본부|양수발전소|사무소|관리단|관리소|"
    r"센터|연구소|원|관|병원|치과병원|대학|대학원|학과|학부|학교|교정|부설학교|공항|항만|처|국|실|과|팀|청사|공장|소|단)$")
# 본체 이름이 들어 있어도 별도 법인·단체인 표지 — 목록 일치로 확정하지 않는다
_SEPARATE_ORG = re.compile(
    r"노동조합|노조|동창회|총동창회|동문회|상조회|후원회|장학회|장학재단|발전기금|공제회|친목회|협의회|봉사단|"
    r"사내근로복지기금|근로복지기금|협력업체|협력사|조합|협회|재단|주식회사|\(주\)|㈜|유한회사|기술지주")


def match_list(name: str) -> tuple | None:
    """공식 목록 대조. (분류, 목록 이름, 세부유형, 출처, 판정) — 판정은 'exact' | 'subunit' | 'separate' | 'unverified'.

    - exact: 정규화한 전체 이름이 목록 이름과 같다
    - subunit: 목록 이름 + 하위 조직 꼬리(지사·본부·사업소 …)만 붙었다, 또는 '상위부처 기관명'/'○○ 부설 기관명'
    - separate: 목록 이름 뒤에 노동조합·동창회·협력업체 같은 별도 단체 표지가 붙었다 → 확정하지 않는다
    - unverified: 그 밖의 꼬리 → 확정하지 않는다
    """
    names = _lists()["names"]
    n = norm(name)
    if not n:
        return None
    if n in names:
        return names[n] + ("exact",)
    toks = (name or "").split()
    m = re.search(r"부설\s*(\S+)$", name or "")
    if m and norm(m.group(1)) in names:
        return names[norm(m.group(1))] + ("subunit",)
    best, rest = None, ""
    for i in range(len(toks) - 1, 0, -1):  # 앞쪽 접두(긴 것부터)
        k = norm(" ".join(toks[:i]))
        if k in names:
            best, rest = k, " ".join(toks[i:])
            break
    if best is None:
        m = re.search(r"부설\s*(\S+)$", name or "")
        if m and norm(m.group(1)) in names:
            return names[norm(m.group(1))] + ("subunit",)
        last = norm(toks[-1]) if toks else ""
        if len(toks) >= 2 and last in names and re.search(r"(?:부|처|청|위원회)$", toks[0]):
            return names[last] + ("subunit",)  # '국방부 한국국방연구원'처럼 상위 부처 + 기관명
    if best is None:  # 공백 없이 붙은 하위 조직(예: 한국수력원자력(주)고리원자력본부, 서울대학교산학협력단)
        for k in names:
            if len(k) >= 4 and n.startswith(k) and (best is None or len(k) > len(best)):
                best = k
        if best is not None:
            rest = n[len(best):]
    if best is None:  # 지역 접두가 붙은 병원 분원(예: 창원경상국립대학교병원 → 경상국립대학교병원)
        sub = [k for k in names if len(k) >= 7 and k.endswith("병원") and k in n]
        if len(sub) == 1:
            return names[sub[0]] + ("subunit",)
        return None
    if _SEPARATE_ORG.search(rest) and not _IUCF.search(rest):
        return names[best] + ("separate",)
    parts = [x for x in re.split(r"\s+", rest) if x]
    if all(_SUBUNIT_TOKEN.search(norm(x)) or _IUCF.search(x) for x in parts):
        return names[best] + ("subunit",)
    return names[best] + ("unverified",)


def _local_gov(name: str) -> str | None:
    """이름이 법정동코드의 시도(+시군구)로 시작하면 그 명칭."""
    L = _lists()
    toks = (name or "").split()
    if not toks:
        return None
    if toks[0] in L["sido"]:
        if len(toks) >= 2 and f"{toks[0]} {toks[1]}" in L["sigungu"]:
            return f"{toks[0]} {toks[1]}"
        return toks[0]
    # '경기도교육청', '경상남도거제교육청'처럼 시도 명칭에 교육청이 붙은 첫 토큰
    for sd in L["sido"]:
        if toks[0].startswith(sd) and re.search(r"교육청$|교육지원청$", toks[0]):
            return sd
    return None


NARA_TYPES = {
    "소110001": "국가기관", "소110002": "지방자치단체", "소110003": "교육기관", "소110004": "공기업",
    "소110005": "준정부기관", "소110006": "기타공공기관", "소110007": "지방공기업", "소110008": "기타기관",
    "소110009": "정부투자기관", "소110010": "지자체 출자출연기관",
}


def _decide(name: str, meta: dict) -> tuple[bool | None, str | None, str, list[str], str]:
    """(public, regime, kind, reasons, basis) — basis: 'list' | 'nara' | 'name'."""
    R: list[str] = []
    it = str(meta.get("instType") or "")
    nara = NARA_TYPES.get(it) or meta.get("instTypeNm") or ""
    if nara:
        R.append(f"나라장터 소관구분: {nara}({it})")
    # 나라장터 교육·실습용 모의 기관(공고번호 T 로 시작). 실제 구매가 아니다 — 2026-12-04 블라인드 표본 오탐 3건
    if re.fullmatch(r"강사용\s*기관|교육용\s*기관|실습용\s*기관", name or ""):
        return False, "기타", "교육용 모의 기관", R + ["나라장터 교육·실습용 모의 공고 — 실제 수요기관 아님"], "name"
    if re.fullmatch(r"각\s*수요기관", name or ""):
        return None, None, "다수 수요기관", R + ["조달청 단가계약 등 수요기관 미특정"], "name"
    hit = match_list(name)
    iucf = bool(_IUCF.search(name or ""))
    if hit and hit[4] in ("separate", "unverified"):
        cat, lname, sub, src, how = hit
        why = ("목록 기관 이름 뒤에 별도 단체 표지(노동조합·동창회·협력업체 등)" if how == "separate"
               else "목록 기관 이름 뒤에 하위 조직으로 확인되지 않는 이름")
        return None, None, f"목록 기관명 포함(별도 조직 가능) — 대조 필요", \
            R + [f"{src} '{lname}'({sub}) 와 이름 앞부분만 일치 — {why}, 같은 기관인지 대조 필요"], "list"
    if hit and hit[0] in ("alio", "local_ent") and it in ("소110008",):
        cat, lname, sub, src, how = hit
        return None, None, "목록·소관구분 불일치 — 대조 필요", \
            R + [f"{src} '{lname}'({sub}) 와 일치하나 나라장터 소관구분은 기타기관 — 같은 기관인지 대조 필요"], "list"
    if hit:
        cat, lname, sub, src, how = hit
        R.append(f"공식 목록 대조: {src} '{lname}'({sub}){' 하위 조직' if how == 'subunit' else ''}")
        if cat == "law":
            return True, "국가", "특별법 법인(시행령 열거)", R + ["판로지원법 제2조제2호다목"], "list"
        if cat == "alio":
            if iucf:
                return None, None, "산학협력단", R + ["산학협력단은 별도 법인 — 판로지원법 해당 여부 사람 확인"], "list"
            return True, "국가", f"공공기관(공운법 {sub})", R + ["판로지원법 제2조제2호라목"], "list"
        if cat == "local_ent":
            return True, "지방", sub, R + ["판로지원법 제2조제2호마목(지방공사·지방공단)"], "list"
        if cat == "local_inv" and re.search(r"의료원", lname):
            return True, "지방", "지방의료원(추정)", R + ["클린아이 출연기관 목록에 있으나 이름상 지방의료원 — 판로지원법 제2조제2호바목(지방의료원 공식 목록 미확보, 추정)"], "name"
        if cat == "local_inv":
            return False, "지방", f"지방 출자·출연기관({sub})", R + ["판로지원법 제2조제2호 열거(마목은 지방공사·공단만)에 없음"], "list"
        if cat == "univ":
            if sub in ("국립", "공립", "국립대법인", "특별법국립"):
                if iucf:
                    return None, None, "국립대 산학협력단", R + ["국립대학 산학협력단은 별도 법인 — 아목 해당 여부 사람 확인"], "list"
                reg = "지방" if sub == "공립" else "국가"
                return True, reg, f"국립·공립 대학({sub})", R + ["판로지원법 제2조제2호아목(국립·공립 교육기관)"], "list"
            if sub == "사립":
                return False, "기타", "사립대 산학협력단" if iucf else "사립대학", R + ["사립 — 판로지원법 공공기관 아님"], "list"
            if sub == "특별법법인" and _GIST.search(lname):
                # N-11(2026-12-01): 과학기술원은 판로지원법 제2조제2호 가~사목 어디에도 없다 — 국가기관(국가재정법 제6조) 아님,
                # 시행령 제2조제1항 열거 특별법 법인(중기중앙회·농협·수협·산림조합·한국은행·대한상의) 아님, 공운법 지정 목록
                # (알리오, refdata as_of)에 없음(지정 해제), 아목은 국립·공립 교육기관만. 한국해양과학기술원(알리오 기타공공기관)은 다른 기관.
                return False, "기타", "과학기술원(특별법 법인)", R + [
                    "판로지원법 제2조제2호 열거에 없음: 시행령 제2조제1항 특별법 법인 목록·알리오 공운법 지정 목록 모두 해당 없음"], "list"
            return None, None, f"대학({sub})", R + [f"설립구분 '{sub}' — 판로지원법 열거 해당 여부 사람 확인"], "list"
    lg = _local_gov(name)
    if lg and re.search(r"교육청|교육지원청", name or ""):
        if _SCHOOL.search(name) or re.search(r"학교\s*$", name or ""):
            if it == "소110003":
                return True, "지방", "교육청 소속 공립학교", R + [f"{_lists()['meta']['bjd']} 시도 '{lg.split()[0]}' 교육청 소속, 소관구분 교육기관 — 판로지원법 제2조제2호아목"], "nara"
            if it == "소110008":
                return False, "기타", "교육청 소속 사립학교", R + ["교육청 소속이나 소관구분 '기타기관'(사립 학교가 여기에 분류됨)"], "nara"
            return None, "지방", "교육청 소속 학교(공립·사립 미확인)", R + ["소관구분 없음 — 공립 여부 추정 불가"], "name"
        return True, "지방", "시·도 교육청", R + [f"{_lists()['meta']['bjd']} 시도 '{lg.split()[0]}' + 교육청 — 판로지원법 제2조제2호사목"], "list"
    if lg and not re.search(r"조합|협회|주식회사|\(주\)|㈜|재단|법인|복지관|대학|산학협력", name or ""):
        if it in ("", "소110002", "소110001"):
            return True, "지방", "지방자치단체", R + [f"{_lists()['meta']['bjd']} '{lg}' — 판로지원법 제2조제2호나목"], "list"
    # 나라장터 소관구분
    if it in ("소110001",):
        return True, "국가", "국가기관", R + ["판로지원법 제2조제2호가목(나라장터 소관구분 근거)"], "nara"
    if it == "소110002":
        return True, "지방", "지방자치단체", R + ["판로지원법 제2조제2호나목(나라장터 소관구분 근거)"], "nara"
    if it in ("소110004", "소110005", "소110006", "소110009"):
        return None, "국가", f"공공기관({nara}) — 알리오 목록 불일치", R + ["나라장터는 공공기관이나 알리오 지정 목록에 없음 — 대조 필요"], "nara"
    if it == "소110007":
        return None, "지방", "지방공기업 — 클린아이 목록 불일치", R + ["나라장터는 지방공기업이나 클린아이 목록에 없음 — 대조 필요"], "nara"
    if it == "소110010":
        return False, "지방", "지자체 출자·출연기관", R + ["판로지원법 제2조제2호 열거(마목은 지방공사·공단만)에 없음(나라장터 소관구분 근거)"], "nara"
    # 이름 규칙
    public, regime, kind, why = _by_name(name)
    if it == "소110008" and public is not False:
        # 기타기관: 공식 목록(알리오·클린아이·대학알리미·시행령 열거)에 없으면 판로지원법 공공기관 열거에 해당하는 근거가 없다
        if public is True and (kind == "국가기관" or "의료원" in kind):
            return True, ("지방" if "의료원" in kind else "국가"), kind, R + [why + " — 이름 규칙(추정)"], "name"
        return False, "기타", "기타기관(공식 목록에 없음)", \
            R + ["공식 목록(알리오 공공기관·클린아이 지방공기업·대학알리미·시행령 열거)에 없음 — 판로지원법 제2조제2호 해당 근거 없음"], "list"
    if it == "소110003" and public is None:
        return None, None, "교육기관(미상)", R + [why + " — 추정"], "name"
    return public, regime, kind, R + [why + " — 이름 규칙(추정)"], "name"


def classify(meta: dict, detail: dict | None = None) -> dict:
    """{"public": True|False|None, "regime": "국가"|"지방"|"기타"|None, "kind": str, "reason": str, "basis": str}

    meta: notices.jsonl 한 줄(instType 등 나라장터 소관구분이 있으면 쓴다).
    detail: data/detail/<id>.json (있으면 계약 법령 판정에 사용).
    basis: 'list'(공식 목록) | 'nara'(나라장터 소관구분) | 'name'(이름 규칙 — 추정)
    """
    meta = meta or {}
    name = _name(meta, detail)
    public, regime, kind, R, basis = _decide(name, meta)
    reasons = [f"[{name}]"] + R
    dreg = detail_regime(detail)
    if dreg:
        if public is not False:
            if regime and dreg != regime:
                reasons.append(f"상세 법령구분 '{dreg}'(기관 유형으로는 '{regime}') — 상세를 따름")
            else:
                reasons.append(f"상세 법령구분: {dreg}")
            regime = dreg
        else:
            regime = "기타"
    elif public is False:
        regime = "기타" if regime is None else regime
    return {"public": public, "regime": regime, "kind": kind, "reason": "; ".join(reasons), "basis": basis}


def is_local(meta_or_name, detail: dict | None = None) -> bool:
    """letter.is_local() 대체: 지방계약법 적용으로 보이는지."""
    meta = {"dminsttNm": meta_or_name} if isinstance(meta_or_name, str) else meta_or_name
    return classify(meta, detail)["regime"] == "지방"
