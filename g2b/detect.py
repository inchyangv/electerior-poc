"""'직접생산 요구 공고인데 규격은 대기업/외산 제품'인 패턴 탐지."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# 직접생산·중소기업자간 경쟁 요구 신호
DIRECT_PROD = re.compile(
    r"직접\s*생산\s*확인|직접\s*생산\s*증명|직접생산\s*업체|중소기업자\s*간\s*경쟁|중소기업\s*간\s*경쟁\s*제품"
)
# "해당 없음" 류 부정 문맥
NEGATION = re.compile(r"해당\s*없|해당하지|아님|제외|대상이?\s*아닌|적용하지")

_KO = r"(?<![가-힣])"  # 한글 단어 중간 매칭 방지(예: '남삼성' 등)
BRANDS_TOML = Path(__file__).with_name("brands.toml")


def load_rules(path: Path = BRANDS_TOML) -> dict:
    """brands.toml 을 읽어 {brands: {이름: 정규식}, brand_exclude, false_positive, model_only} 로 돌려준다."""
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    sub = lambda x: x.replace("{KO}", _KO)  # noqa: E731
    brands = {k: "|".join(sub(x) for x in (v if isinstance(v, list) else [v])) for k, v in raw["brands"].items()}
    mo = dict(raw.get("model_only") or {})
    if mo:
        mo["cue"] = [c.replace("{token}", mo["token"]) for c in mo["cue"]]
    return {"brands": brands, "brand_exclude": raw.get("brand_exclude") or {}, "issuer_alias": raw.get("issuer_alias") or {},
            "false_positive": raw.get("false_positive") or {}, "model_only": mo}


RULES = load_rules()
BRANDS: dict[str, str] = RULES["brands"]
BRAND_RE = {k: re.compile(v, re.IGNORECASE) for k, v in BRANDS.items()}
BRAND_EXCLUDE = {
    k: (re.compile(v["after"], re.I) if v.get("after") else None, re.compile(v["before"], re.I) if v.get("before") else None)
    for k, v in RULES["brand_exclude"].items()
}
MODEL_CUES = [re.compile(c) for c in RULES["model_only"].get("cue", [])]
NOT_MODEL = re.compile(RULES["model_only"].get("not_model", r"(?!)"), re.I)
MODEL_ONLY_BRAND = "(모델단독)"

# 모델명처럼 보이는 토큰: 영문 1~6 + 숫자 2+ (하이픈/영숫자 꼬리 허용)
MODEL = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Z]{1,6}-?\d{2,}[A-Z0-9]*|\d{2,3}[A-Z]{1,4}\d{2,}[A-Z0-9]*)(?:-[A-Z0-9]+)*(?![A-Za-z0-9])"
)
# 모델로 오인하기 쉬운 규격·표준 표기
MODEL_STOP = re.compile(r"^(?:KS|ISO|IEC|KC|IP|USB|HDMI|DDR|SSD|HDD|LED|FHD|UHD|AC|DC|CAT|RS|A|B|M|PM|NO|TEL|FAX)-?\d+$"
                        r"|^RS-?(?:232|422|485)[A-Z]?$|^(?:DP|PCIE|SATA|WIFI|BT|LTE|IEEE)\d", re.I)
EQUIV = re.compile(r"동등\s*(?:품|이상|수준)|동급\s*(?:사양\s*)?이상|동등\s*사양\s*이상|동등하거나|동등\s*또는|이와\s*동등|상당\s*품|or\s+equal", re.I)
# 브랜드 언급이 규격 지정이 아닌 문맥(참여 제한 안내, 호환 대상 기존 설비 등)
BENIGN = re.compile(RULES["false_positive"]["benign"])
# 브랜드를 강제하는 표현(모델명이 없어도 지정으로 본다)
MANDATE = re.compile(r"반드시|정품|순정|에\s*한함|한하여|로\s*한정|지정\s*제품|제품으로\s*납품|제품을\s*사용|제품으로\s*사용|제품으로\s*한다")
# 강제 표현을 부정하는 꼬리(감사 12): '한정하지 않는다', '사용할 필요가 없다', '한하지 아니한다'
NEG_MANDATE = re.compile(r"(?:하지|되지|지)\s*(?:않|아니)|않는다|아니한다|아니함|아님|필요(?:가|는|성은)?\s*없|없다|없음|무관|불요|불필요")
# 문서 전체에 '특정 상표를 지정하지 않는다'는 선언
NON_DESIGNATION = re.compile(r"특정\s*(?:상표|제품|모델|제조사|업체|브랜드)[^.\n]{0,20}(?:지정하지|한정하지|의미하지|요구하지|아님|아니며)"
                             r"|(?:상표|모델|제조사)[^.\n]{0,8}(?:을|를)?\s*지정하지\s*(?:않|아니)")


def mandate_in(seg: str) -> bool:
    """문장 안에 부정되지 않은 강제 표현이 있는가. 강제 표현 뒤 같은 절(40자) 안에 부정 꼬리가 있으면 강제가 아니다."""
    for m in MANDATE.finditer(seg or ""):
        tail = re.split(r"[.。;]|다\.", seg[m.end() : m.end() + 40])[0]
        if not NEG_MANDATE.search(tail):
            return True
    return False
CLOSED_LIST = re.compile(r"(?:제품|것)으로\s*(?:사용|납품|설치)\s*한다|(?:제품|것)으로\s*한정|에\s*한(?:함|한다)|로\s*한정")
# 공고명이 기존 설비에 대한 작업(부착·유지보수·수리·부품)이면 완제품 상표는 작업 대상 설비로 본다(day1 이후 추가)
SERVICE_TITLE = re.compile(r"부착|저감\s*장치|유지\s*보수|유지\s*관리|수리|정비|점검|부품|소모품|이전\s*설치|철거|개보수|성능\s*개선")
# 제조업체로 입찰을 제한한 공고(나라장터 상세의 '제조여부' 항목)
MFG_ONLY = re.compile(r"제조물품으로\s*제한")
COMPAT = re.compile(r"호환|연동|프로토콜|protocol|\bCommand\b|기존|기설치|기\s*설치|운영\s*중|사용\s*중|증설|확장")
# 기존 설비를 가리키는 말(강제 표현의 호환 문맥이 정당 사유인지 가를 때)
EXISTING = re.compile(r"기존|기설치|기\s*설치|기\s*장착|장착된|운영\s*중|사용\s*중|설치된|보유|증설|확장|교체|유지\s*보수")
EXISTING_WINDOW = 300  # 기존 설비 문맥은 보통 앞뒤 문단에서 밝힌다(예: '가상화 서버(Dell R770)에 메모리 증설')

WINDOW = 90


@dataclass
class Hit:
    brand: str
    matched: str
    models: list[str]
    equiv: bool
    compat: bool
    snippet: str
    source: str = ""
    mandate: bool = False
    local_equiv: bool = False
    model_only: bool = False  # 브랜드명 없이 모델만 지정(P 등급 후보). brand == "(모델단독)"
    # 문장·표 문맥에서 본 브랜드의 역할. "requirement"(요구 규격)만 A·T 근거가 된다.
    # component_maker(구성품 표의 제조사 열) / multi_brand(여러 제조사 열거) / example(예시·참고)
    # price_source(내역서 단가 출처) / issuer(발주기관 자신의 이름) / reference_doc(규정·서식·안내문)
    role: str = "requirement"
    role_why: str = ""
    doc_type: str = ""  # classify_doc() 결과
    product: str = ""  # 같은 줄·문장에서 브랜드 앞(또는 모델 바로 뒤)에 있는 완제품 품목명(S 등급 판정용)


@dataclass
class Finding:
    direct_prod: bool = False
    direct_prod_snippets: list[str] = field(default_factory=list)
    mfg_only: bool = False
    hits: list[Hit] = field(default_factory=list)
    grade: str = "-"

    m_reason: str = ""  # M 판정 또는 제외 사유(m_candidate 결과)
    # 자동 발송 판단용(send.py). confidence: "high"|"medium"|"low", score: 0~1
    confidence: str = "low"
    confidence_score: float = 0.0
    reasons: list[str] = field(default_factory=list)  # 위반을 뒷받침하는 신호
    counter_signals: list[str] = field(default_factory=list)  # 정당 사유·오탐 가능성 신호
    doc_types: dict[str, str] = field(default_factory=dict)  # 출처 → 문서 종류

    @property
    def brands(self) -> list[str]:
        return sorted({h.brand for h in self.hits if not h.model_only})

    @property
    def model_hits(self) -> list[Hit]:
        return [h for h in self.hits if h.model_only]


def _snip(text: str, a: int, b: int, pad: int = WINDOW) -> str:
    s = text[max(0, a - pad) : min(len(text), b + pad)]
    return re.sub(r"\s+", " ", s).strip()


# 직접생산·중소기업자간 경쟁 문구가 '규정 이름'으로만 나온 경우(적용 법규 목록) — 요구가 아니다
REG_NAME_AFTER = re.compile(r"^[^.\n]{0,40}?(?:세부\s*기준|확인\s*기준|운영\s*요령|이행능력\s*심사|관한\s*(?:법률|규정|기준|고시)|시행령|시행규칙|고시|규정|지침)")
REQ_WORDS = re.compile(r"소지|제출|발급|증명서를|확인서를|참가\s*자격|에\s*한함|로\s*제한|대상으로|업체(?:만|로)|한\s*자\b|자에\s*한")
LIST_BULLET = re.compile(r"(?:^|\n)\s*[◦○•·▪\-※]\s*[^\n]*$")


def is_regulation_name(text: str, a: int, b: int) -> bool:
    """'◦중소기업자간경쟁제품 중 물품의 구매에 관한 이행능력심사 세부기준'처럼 적용 규정 목록 속 이름인가."""
    after = text[b : b + 60]
    if not REG_NAME_AFTER.search(after):
        return False
    seg = sentence_at(text, a, b)
    return not REQ_WORDS.search(seg) or bool(LIST_BULLET.search(text[max(0, a - 80) : a]))


def find_direct_prod(text: str) -> list[str]:
    out = []
    for m in DIRECT_PROD.finditer(text):
        ctx = text[m.start() : m.end() + 40]
        if NEGATION.search(ctx):
            continue
        if is_regulation_name(text, m.start(), m.end()):
            continue
        if re.search(r"확인\s*기준.{0,35}위반|확인.{0,20}취소", " ".join(ctx.split())):
            continue  # 공통 제재 안내는 직접생산 참가자격 요구가 아니다.
        out.append(_snip(text, m.start(), m.end(), 60))
        if len(out) >= 5:
            break
    return out


# ---------------------------------------------------------------- 문서 종류

DOC_TYPES = ("notice", "spec", "boq", "component_list", "regulation", "outside", "title", "other")
_NAME_TYPES = [
    ("regulation", re.compile(r"운영규정|지정[·ㆍ]?관리\s*규정|유의사항|유의서|특수조건|일반조건|계약조건|세부기준|청렴|서약|안내문|안내자료|"
                              r"서식|각서|확약|위임장|신청서|확인서|사업자등록|등기\s*(?:부|사항)|법인\s*등기|약관|협약서|요청사유서|사유서|매뉴얼|지침")),
    # '등기'만 쓰면 '보안등기구·가로등기구'(조명 품목) 공고문이 규정 문서로 분류됐다(2026-12-02 LH 공고에서 발견)
    ("boq", re.compile(r"내역|산출|물량|단가|견적|원가|가격")),
    ("component_list", re.compile(r"우수제품_?규격서|우수조달|규격추가")),
    ("spec", re.compile(r"규격|시방|사양|과업|제안요청|명세|도면|스펙|SPEC", re.I)),
    ("notice", re.compile(r"공고|입찰|견적제출|안내공고")),
]
_COUNTRY = r"(?:대한민국|한국|중국|베트남|미국|일본|대만|태국|말레이시아|독일|인도네시아|멕시코|필리핀|인도|영국|프랑스|이탈리아|스위스|체코|폴란드|헝가리|싱가포르|국내|국산)"
_COMPONENT_HEADER = re.compile(r"제조(?:사|자|업체)\s*(?:명\s*)?[\t ]*원산지|원산지[\t ]*제조(?:사|자)|자재소요량|제조국")
_ARTICLE = re.compile(r"^\s*제\s*\d+\s*조\s*\(", re.M)


def classify_doc(name: str, text: str) -> str:
    """출처 문서의 종류. 파일명 규칙에 내용 단서를 더한다.

    notice 공고문 / spec 규격·시방·사양·과업 / boq 내역서 / component_list 우수제품 구성품 표
    regulation 규정·조건·서식·안내 / outside 사전규격·발주계획 단계 첨부 / title 공고명 / other
    """
    if name == "공고명":
        return "title"
    head = text[:3000]
    articles = len(_ARTICLE.findall(text[:60000]))
    comp_rows = len(re.findall(r"(?:EA|개|SET|식|대)\s+\d+\s+\S[^\n]{0,30}?\s" + _COUNTRY + r"(?![가-힣])", text[:200000]))
    base = Path(name).name
    by_name = next((t for t, rx in _NAME_TYPES if rx.search(base)), "")
    if _COMPONENT_HEADER.search(text[:200000]) and comp_rows >= 3:
        t = "component_list"
    elif by_name in ("regulation", "boq", "component_list", "spec", "notice"):
        t = by_name
    elif articles >= 8 and re.search(r"제\s*1\s*조\s*\(\s*목적", text[:20000]):
        t = "regulation"  # 조문 체계 문서(규정·약관·일반조건)
    elif re.search(r"입찰\s*공고|입찰참가\s*자격|공고합니다|견적서?\s*제출\s*안내", head):
        t = "notice"
    elif re.search(r"규\s*격\s*서|시\s*방\s*서|사\s*양\s*서|과업\s*지시|제안\s*요청|구매\s*규격", head):
        t = "spec"
    elif len(re.findall(r"단가|금액|수량", head)) >= 3:
        t = "boq"
    else:
        t = "other"
    if re.match(r"^(사전규격|발주계획)", name) and t != "regulation":
        return "outside"
    if by_name == "regulation" and t == "notice":  # 파일명이 서식·안내면 공고문 본문으로 보지 않는다
        t = "regulation"
    return t


# ---------------------------------------------------------------- 문장 단위 역할 판정

_EXAMPLE = re.compile(r"예시|예\)|예:|참고용|참고\s*모델|참고\s*사양|참조용|일례|(?<![동균평초중고1-9])등\s*(?:의|과|을|를|이|으로|에서)?\s*(?:제품|업체|제조사)?(?:\s|$|,)")
_PRICE_SRC = re.compile(r"물가\s*자료|유통\s*물가|거래\s*가격|조달\s*가|조달/기타|적용\s*단가|견적\s*가|가격\s*조사|시중\s*가")
# 구매 품목이 아니라 작업 대상인 기존 설비를 가리키는 표현(2026-11-30 day1 오탐 R26BK01864422 이후 추가)
_TARGET_EQUIP = re.compile(r"부착\s*대상|설치\s*대상|적용\s*대상|대상\s*설비|교체\s*대상|점검\s*대상|유지\s*보수\s*대상|정비\s*대상|수리\s*대상|"
                           r"기\s*설치(?:된)?|기존(?:에)?\s*설치(?:된)?|기존\s*(?:설비|장비|제품|시스템)|기\s*운용|운용\s*중인|설치되어\s*있는|보유\s*(?:장비|설비)")
_TARGET_HEADER = re.compile(r"(?:부착|설치|적용|교체|점검|정비|수리)\s*대상[^\n]{0,80}(?:제조사|모델)")
_MAKER_TABLE = re.compile(r"(?:^|\n)[^\n]{0,40}(?:Manufacturer|Maker|제조\s*사|제조\s*업체|메이커)[^\n]{0,80}(?:\n|$)", re.I)
_SUBCOMPONENT = re.compile(r"Image\s*Sensor|CMOS|이미지\s*센서|칩\s*셋|chipset|SoC\b|\bCPU\b|컨트롤러\s*칩", re.I)
_SENT_END = re.compile(r"(?:다\.|\.\s|。|\n\s*\n|\n(?=\s*(?:[-•○◦※▪■□①-⑳]|\d+[.)]|[가-하][.)])))")


def sentence_at(text: str, a: int, b: int, limit: int = 220) -> str:
    """a~b 를 포함하는 문장(또는 표 한 줄)."""
    lo = max(0, a - limit)
    left = text[lo:a]
    ends = list(_SENT_END.finditer(left))
    start = lo + ends[-1].end() if ends else lo
    m = _SENT_END.search(text, b, min(len(text), b + limit))
    end = m.end() if m else min(len(text), b + limit)
    return text[start:end]


_COMPANY = re.compile(r"(?:Ltd|Corp|Co\.|Inc|GmbH|Company|㈜|\(주\)|주식회사|산업|공업|화학|페인트|Paint)", re.I)


def _other_maker_rows(text: str, lo: int, hi: int, brand: str) -> bool:
    """제조사 표의 위·아래 3행 안에 다른 제조사(사전 브랜드 또는 회사 표기)가 있는가 — 복수 제조사 승인 목록인지 판별."""
    above = [r for r in text[max(0, lo - 400) : lo].splitlines() if r.strip()][-3:]
    below = [r for r in text[hi : hi + 400].splitlines() if r.strip()][:3]
    own = BRAND_RE[brand]
    return any(_other_brands(r, brand) or (_COMPANY.search(r) and not own.search(r)) for r in above + below)


def _other_brands(seg: str, brand: str) -> set[str]:
    return {k for k, rx in BRAND_RE.items() if k != brand and rx.search(seg)}


def brand_role(text: str, a: int, b: int, brand: str, agency: str = "") -> tuple[str, str]:
    """브랜드 한 번 언급의 역할과 사유."""
    after, before = text[b : b + 24], text[max(0, a - 400) : a]
    line_lo = text.rfind("\n", 0, a) + 1
    line_hi = text.find("\n", b)
    line = text[line_lo : line_hi if line_hi != -1 else len(text)]
    ag = (agency or "").upper().replace(" ", "")
    if ag and (text[a:b].upper().replace(" ", "") in ag
               or any(x.upper() in ag for x in RULES["issuer_alias"].get(brand, []))):
        return "issuer", "발주기관 자신의 상호"
    if re.match(r"^\s*(?:\(주\)|㈜|주식회사|Corp\.?|Co\.,?\s*Ltd\.?|Inc\.?)?[\s,]*" + _COUNTRY + r"(?![가-힣])", after) or (
        _COMPONENT_HEADER.search(before) and re.search(_COUNTRY, after)
    ):
        return "component_maker", "구성품 표의 제조사·원산지 열"
    if _MAKER_TABLE.search(before) and (line.strip().startswith(text[a:b]) or len(line.strip()) < 80) \
            and _other_maker_rows(text, line_lo, line_hi if line_hi != -1 else len(text), brand):
        return "maker_list", "제조사 목록 표의 한 행(복수 제조사 승인 목록)"
    if _SUBCOMPONENT.search(text[max(0, a - 30) : b + 30]):
        return "subcomponent", "부품(센서·칩셋 등) 제조사 표기"
    seg = sentence_at(text, a, b)
    others = _other_brands(seg, brand)
    if others and re.search(r"[/,·ㆍ]|또는|및|\b등\b|등\s", seg):
        if CLOSED_LIST.search(seg) and not re.search(r"(?<![동균평초중고1-9])등\s|등의|동등|동급", seg):
            # '삼성 또는 LG제품으로 사용한다' — 열거된 상표로만 한정(닫힌 목록). day1 R26BK01861026 이후 추가
            return "requirement", f"열거된 상표로만 한정({', '.join(sorted(others | {brand}))[:40]})"
        return "multi_brand", f"여러 제조사 열거({', '.join(sorted(others))[:40]})"
    if re.search(r"[A-Za-z가-힣]\s*/\s*" + re.escape(text[a:b]) + r"|" + re.escape(text[a:b]) + r"\s*/\s*[A-Za-z가-힣]", text[max(0, a - 15) : b + 15]):
        return "multi_brand", "다른 제조사와 / 로 나란히 적힘"
    if _TARGET_EQUIP.search(line) or _TARGET_EQUIP.search(text[max(0, a - 120) : a]) or _TARGET_HEADER.search(before[-300:]):
        return "target_equipment", "대상·기존 설비(부착·설치·교체·점검 대상)"
    if _PRICE_SRC.search(line) or _PRICE_SRC.search(seg):
        return "price_source", "내역서 단가 출처(물가자료·조달가)"
    if _EXAMPLE.search(seg):
        return "example", "예시·참고·'등' 문맥"
    return "requirement", ""


# 완제품 품목명(S 등급은 이 품목의 상표·모델 지정에 한정 — 조립PC·장비 규격서의 부품 상표를 거르기 위함)
FINISHED = re.compile(
    r"모니터|노트북|노트\s*PC|데스크[톱탑]|컴퓨터|\bPC\b|워크스테이션|서버|프린터|복합기|복사기|스캐너|프로젝터|전자\s*칠판|"
    r"\bTV\b|텔레비전|디스플레이|사이니지|냉난방기|에어컨|실외기|실내기|공기조화기|히트펌프|가스열펌프|\bGHP\b|\bEHP\b|냉장고|세탁기|정수기|공기\s*청정기|"
    r"태블릿|카메라|CCTV|\bNVR\b|\bDVR\b|스위치|라우터|\bUPS\b|무정전|전광판|스피커|앰프|빔\s*프로젝터|교탁|키오스크|"
    r"엘리베이터|승강기|보일러|발전기|변압기|배전반|조명|등기구", re.I)
# 부품·주변기기(이것과 브랜드가 붙어 있으면 완제품 지정이 아니라 구성품 사양으로 본다)
COMPONENT = re.compile(
    r"\bCPU\b|프로세서|메모리|\bRAM\b|\bDDR\d|\bSSD\b|\bHDD\b|NVMe|M\.2|그래픽|\bGPU\b|\bVGA\b|메인\s*보드|마더\s*보드|"
    r"파워|\bPSU\b|케이스|쿨러|칩\s*셋|센서|패널|배터리|어댑터|키보드|마우스|헤드셋|저장\s*장치|스토리지|하드\s*디스크|"
    r"드라이브|랜\s*카드|NIC|컨트롤러|모듈|부품|압축기|팬\b", re.I)


def product_noun(text: str, a: int, b: int) -> str:
    """브랜드(a~b)가 가리키는 완제품 품목명. 같은 줄의 앞 60자 안 마지막 품목명(사이에 부품명이 없을 것),
    없으면 모델 뒤 30자 안의 품목명. 찾지 못하면 빈 문자열."""
    # 표 셀이 줄바꿈으로 나뉘는 문서(HWP 표)가 많아 줄 경계 대신 앞 40자(문장 끝 '다.' 이후)를 본다
    lo = a - 40 if a >= 40 else 0
    cut = text.rfind("다.", lo, a)
    before = text[(cut + 2 if cut != -1 else lo) : a]
    ms = list(FINISHED.finditer(before))
    if ms:
        last = ms[-1]
        if not COMPONENT.search(before[last.end():]) and not COMPONENT.search(text[b : b + 6]):
            return last.group(0)
        return ""
    hi = text.find("\n", b)
    after = text[b : min(b + 40, hi if hi != -1 else len(text))]
    m = FINISHED.search(after)
    if m and not COMPONENT.search(after[: m.start()]) and not COMPONENT.search(before[-25:]):
        return m.group(0)
    return ""


def find_brand_hits(text: str, source: str = "", agency: str = "") -> list[Hit]:
    hits: list[Hit] = []
    for brand, rx in BRAND_RE.items():
        n = 0
        for m in rx.finditer(text):
            ctx = text[max(0, m.start() - WINDOW) : m.end() + WINDOW]
            if BENIGN.search(ctx):
                continue
            if VENUE.match(text[m.end() : m.end() + 12]):
                continue
            ex_after, ex_before = BRAND_EXCLUDE.get(brand, (None, None))
            if ex_after and ex_after.search(text[m.end() : m.end() + 30]):
                continue
            if ex_before and ex_before.search(text[max(0, m.start() - 60) : m.start()]):
                continue
            near = text[max(0, m.start() - 10) : m.end() + 60]
            models = [x for x in MODEL.findall(near) if not MODEL_STOP.match(x)]
            role, why = brand_role(text, m.start(), m.end(), brand, agency)
            seg = sentence_at(text, m.start(), m.end())
            hits.append(
                Hit(
                    role=role,
                    role_why=why,
                    product=product_noun(text, m.start(), m.end()),
                    brand=brand,
                    matched=m.group(0),
                    models=models[:4],
                    equiv=bool(EQUIV.search(ctx)),
                    local_equiv=bool(EQUIV.search(seg)),  # 동등 이상은 그 상표가 나온 문장에 걸려야 한다(다른 품목·용량 문장 제외)
                    compat=bool(COMPAT.search(ctx)),
                    mandate=bool(MANDATE.search(text[max(0, m.start() - 30) : m.end() + 40])) and mandate_in(seg),
                    snippet=_snip(text, m.start(), m.end()),
                    source=source,
                )
            )
            h = hits[-1]
            if h.mandate and h.compat and not EXISTING.search(text[max(0, m.start() - EXISTING_WINDOW) : m.end() + EXISTING_WINDOW]):
                # 강제 문장의 '호환·연동'이 기존 설비가 아니라 요구 성능(예: 'PC통신 호환되어 중앙제어가 가능한 ○○ 제품으로 한다')이면 정당 사유가 아니다
                h.compat = False
            n += 1
            if n >= 8:  # 브랜드당 상한
                break
    return hits


def find_model_only(text: str, source: str = "") -> list[Hit]:
    """브랜드명 없이 '모델/형식' 표지와 함께 적힌 모델 번호. 동등 이상 문맥·브랜드 인접은 제외."""
    hits, seen = [], set()
    for rx in MODEL_CUES:
        for m in rx.finditer(text):
            x = next(g for g in m.groups() if g)
            if x in seen or MODEL_STOP.match(x) or NOT_MODEL.search(x):
                continue
            ctx = text[max(0, m.start() - WINDOW) : m.end() + WINDOW]
            if any(r.search(text[max(0, m.start() - 40) : m.end() + 30]) for r in BRAND_RE.values()):
                continue  # 브랜드와 같이 적힌 모델은 find_brand_hits 몫
            seen.add(x)
            hits.append(Hit(
                brand=MODEL_ONLY_BRAND, matched=x, models=[x], equiv=bool(EQUIV.search(ctx)),
                local_equiv=bool(EQUIV.search(ctx)), compat=bool(COMPAT.search(ctx)),
                snippet=_snip(text, m.start(), m.end()), source=source, model_only=True,
            ))
            if len(hits) >= 8:
                return hits
    return hits


def grade(direct_prod: bool, hits: list[Hit]) -> str:
    """T: 제한 없이 특정 상표 강제 / A: 직접생산 요구 + 브랜드·모델 단독 지정 / B: 브랜드·모델 + '동등 이상' 또는 호환 문맥
    C: 브랜드명만 언급 / P: 직접생산·제조 제한 공고에 브랜드 없이 모델만 지정(동등 이상 없음) / -: 해당 없음"""
    model_only = [h for h in hits if h.model_only and h.role == "requirement"]
    mention = [h for h in hits if not h.model_only]
    # A·T·B 의 근거는 요구 규격으로 쓰인 브랜드만. 구성품 표·열거·예시·단가 출처·규정 문서의 언급은 C(언급)로만 센다.
    hits = [h for h in mention if h.role == "requirement" and h.doc_type not in ("regulation", "component_list")]
    # T: 제한 여부와 무관하게 특정 상표를 강제(동등 이상·호환 문맥 없음)
    forced = any(h.mandate and not h.local_equiv and not h.compat for h in hits)
    if not direct_prod or not hits:
        if forced:
            return "T"
        if direct_prod and any(not h.equiv and not h.compat for h in model_only):
            return "P"
        return "C" if direct_prod and not hits and any(h.doc_type != "title" and h.role != "issuer" for h in mention) else "-"
    with_model = [h for h in hits if h.models or h.mandate]
    if forced:
        return "A"
    if any(not h.equiv and not h.compat for h in with_model):
        return "A"
    if with_model:
        return "B"
    return "C"


# 직접생산 문구가 있어도 요구로 보지 않는 일반 규정·안내 문서
BOILERPLATE_DOC = re.compile(r"운영규정|유의사항|특수조건|세부기준|입찰유의서|청렴|서약|안내문")
# 특정 업체 제품을 전제로 한 계약(규격서의 브랜드는 그 업체의 구성품 표기)
SKIP_TITLE = re.compile(r"우수조달물품|제3자단가|다수공급자|혁신제품|MAS")

# 다품목 단가계약 품목표(의약품·치료재료·시약·식자재 등): 품목마다 제품·제조사가 다른 연간·그룹별 구매 목록이라
# '한 품목의 상표 지정'이 아니다(week 표본: 수술재료 품목표 3건을 LLM 이 '높음'으로 냄). LLM 선별·판정에서 쓴다.
ITEM_LIST_CAT = re.compile(r"의약품|약품|진료\s*재료|치료\s*재료|수술\s*재료|의료\s*소모품|진료\s*소모품|검사\s*재료|검사\s*시약|진단\s*시약|"
                           r"시약(?!장)|식자재|식재료|급식\s*(?:재료|자재|식품)|부식|보충\s*식품|간식|농산물|수산물|축산물|가공\s*식품")
ITEM_LIST_FORM = re.compile(r"단가|외\s*[\d,]+\s*(?:종|품목|건)|\d+\s*(?:군|그룹)|연간|(?<!\d)(?:\d{4}|\d{2})\s*(?:년|학년)\s*도")  # '27년도'(2자리)도 연도
ITEM_LIST_NOT = re.compile(r"장비|기기|기구|설비|시설|장치|분석기|냉장|냉동|세척기|가구|시스템|공사")


def item_list_purchase(title: str) -> str | None:
    """공고명이 다품목 단가계약 품목표(의약품·치료재료·시약·식자재 등)로 보이면 사유, 아니면 None."""
    t = title or ""
    m = ITEM_LIST_CAT.search(t)
    if not m or ITEM_LIST_NOT.search(t) or not ITEM_LIST_FORM.search(t):
        return None
    return f"다품목 단가계약 품목표로 보임(공고명의 '{m.group(0)}' + 연간·그룹·단가 표지) — 품목별 구매 목록이지 한 품목의 상표 지정이 아님"


# ---------------------------------------------------------------- 수의계약(N-8)
# 근거(data/law): 국가계약법 시행령 제30조제1항·지방계약법 시행령 제30조제1항 — 수의계약도 원칙은 2인 이상 견적이고,
# 추정가격 2천만원 이하(제2호) 등만 1인 견적이 허용된다. 같은 조 제2항: 2천만원 초과 소액수의는 전자조달시스템 견적서 제출
# (= 견적 경쟁 공고) — 이 경우 규격서의 특정 상표 지정은 입찰과 같이 경쟁을 제한한다. 2천만원 이하·1인 견적·수의시담은
# 상대방을 정해 사는 구조라 상표 지정이 곧 위반인지 불확실 → 추천이 아니라 검토(priority).
# 경쟁할 수 없는 정당 사유로 게시된 수의계약(국가 시행령 제26조제1항제2호 — 특정인의 기술·특허·생산자 1인 등,
# 지방 시행령 제25조제1항제4호 — 특정인의 기술·특정한 위치·구조·품질·성능, 우수조달·혁신·성능인증 우선구매)은 사전 필터에서 뺀다.
SUUI_LEGIT = re.compile(r"특허|독점|생산자\s*(?:가|는)?\s*1인|1인\s*생산|우수\s*(?:조달)?\s*(?:제품|물품)|혁신\s*(?:제품|시제품)|성능\s*인증|"
                        r"신기술|신제품|호환|부품\s*교[환체관]|설비\s*확충|이미\s*조달|기존\s*(?:설비|장비|시스템|제품)|중증\s*장애인\s*생산품|"
                        r"제\s*26\s*조\s*제?\s*1\s*항\s*제?\s*2\s*호|제\s*25\s*조\s*제?\s*1\s*항\s*제?\s*[46]\s*호")
# 수의계약에서 '제품 단위로 사는 것이 성격상 당연한' 품목(공고명·품목 줄): 소프트웨어·라이선스·유지보수·수리·부품·소모품·식품 등.
# holdout2 R26BK01845530(실습 소프트웨어 지정)이 사전 필터를 풀었을 때 추천된 오탐 — 소프트웨어 구매는 이 경로에서 뺀다.
SUUI_NONGOODS = re.compile(r"소프트\s*웨어|S/?W(?![A-Za-z])|라이[선센]스|구독|유지\s*(?:보수|관리)|수리|정비|부품|부속|소모품|토너|잉크|카트리지|"
                           r"교체용|증설|업그레이드|호환|리필|약품|시약|식자재|식품|식재료|급식|간식|부식|음료|우유|"
                           r"용역|임차|렌탈|대여|위탁|교육|공연|행사|인쇄|제작\s*물|홍보물|기념품|도서|간행물|구독")


def suui_info(meta: dict | None, docs: list[tuple[str, str]], price: float | None = None) -> dict | None:
    """수의계약 공고면 {method, reason, legit, nongoods, small, one}, 아니면 None.
    method: 공고상세 '낙찰방법', reason: '수의계약 사유', legit: 정당 사유 문구, nongoods: 제품 단위 구매가 당연한 품목,
    small: 추정가격 2천만원 이하(또는 사유에 그렇게 적힘)·미상, one: 1인 견적·수의시담(상대방을 정해 협상)."""
    meta = meta or {}
    head = "\n".join(t for n, t in docs if n.startswith("00_공고상세") and t)
    method_m = re.search(r"낙찰방법\s*:\s*([^\n/]+)", head)
    method = (method_m.group(1).strip() if method_m else "")
    if not (re.search(r"수의", meta.get("cntrctCnclsMthdNm") or "") or re.search(r"수의", method)):
        return None
    reason_m = re.search(r"수의계약\s*사유\s*:\s*([^\n]*)", head)
    reason = reason_m.group(1).strip() if reason_m else ""
    item_line = " ".join(re.findall(r"(?m)^\s*품목\s*:\s*([^\n/]*)", head))
    title = meta.get("bidNtceNm") or ""
    lg = SUUI_LEGIT.search(reason)
    ng = SUUI_NONGOODS.search(title + " " + item_line)
    p = float(price or 0)
    small = (0 < p <= 20_000_000) or not p or bool(re.search(r"2\s*천\s*만\s*원\s*이하|2,?000\s*만\s*원\s*이하", reason))
    # 1인 견적이 허용되는 상대방(여성·장애인·사회적기업 등, 시행령 제30조제1항 단서)·1인 견적·수의시담
    one = bool(re.search(r"1인|여성\s*기업|장애인\s*기업|사회적\s*(?:기업|협동)|자활|보훈|국가\s*유공자|농공\s*단지", reason + " " + method)) or method.startswith("수의시담") and "2인" not in method
    return {"method": method, "reason": reason[:120], "legit": lg.group(0) if lg else "", "nongoods": ng.group(0) if ng else "",
            "small": small, "one": one, "price": p}


# 문서 전체에 적용되는 동등 이상 허용 조항
DOC_EQUIV = re.compile(
    r"(?:모델명?|제조사|상표|사양|내역서|시방서)[^.\n]{0,60}(?:참고용|동등\s*이상|동급\s*이상)|동등\s*(?:규격\s*)?이상[^.\n]{0,20}(?:납품|제품이어야|인정)"
)
# 브랜드명이 들어간 장소·건물 이름
VENUE = re.compile(RULES["false_positive"]["venue"])


def analyze(docs: list[tuple[str, str]], title: str = "", agency: str = "") -> Finding:
    """docs: (출처 이름, 텍스트) 목록 — 한 공고의 공고문·규격서·내역서 전체. agency: 수요기관명(있으면 자기 상호 언급 제외)."""
    f = Finding()
    texts = {}
    for source, text in docs:
        if not text:
            continue
        dt = classify_doc(source, text)
        f.doc_types[source] = dt
        texts[source] = text
        dp = [] if (BOILERPLATE_DOC.search(source) or dt in ("regulation", "component_list")) else find_direct_prod(text)
        if dp:
            f.direct_prod = True
            f.direct_prod_snippets += [f"[{source}] {s}" for s in dp[:2]]
        if MFG_ONLY.search(text):
            f.mfg_only = True
        for h in find_brand_hits(text, source, agency):
            h.doc_type = dt
            if dt in ("regulation", "component_list") and h.role == "requirement":
                h.role, h.role_why = "reference_doc", f"{dt} 문서 안의 언급"
            f.hits.append(h)
        if source != "공고명":
            for h in find_model_only(text, source):
                h.doc_type = dt
                if dt in ("regulation", "component_list"):
                    h.role, h.role_why = "reference_doc", f"{dt} 문서 안의 모델"
                f.hits.append(h)
    if SERVICE_TITLE.search(title or ""):
        for h in f.hits:
            if h.role == "requirement" and not h.mandate and not h.model_only:
                h.role, h.role_why = "target_equipment", "공고명이 설치·부착·유지보수·부품 성격 — 상표는 작업 대상 설비로 봄"
    nondes = {s for s, t in texts.items() if NON_DESIGNATION.search(t)}
    for h in f.hits:  # '특정 상표를 지정하지 않는다'고 선언한 문서의 강제 표현은 강제로 보지 않는다(감사 12)
        if h.source in nondes:
            h.mandate, h.equiv, h.local_equiv = False, True, True
    equiv_docs = {s for s, t in texts.items() if DOC_EQUIV.search(t)} | nondes
    if equiv_docs:
        for h in f.hits:
            h.equiv = True
    if SKIP_TITLE.search(title):
        f.grade = "-"
    else:
        f.grade = grade(f.direct_prod or f.mfg_only, f.hits)
        if f.grade in ("-", "C"):
            s_hits = single_designation(f.hits, texts, title)
            if s_hits:
                f.grade = "S"
    _confidence(f, title, equiv_docs)
    return f


REFERENCE_WORDS = re.compile(r"동등하거나|참고\s*용|참고\s*(?:모델|제품|사양)|예시|예\)|특정\s*(?:제품|제조사|모델)[^.\n]{0,15}(?:아님|아니며|의미하지)|동등\s*(?:이상|품)|동급\s*(?:사양\s*)?이상|동등\s*사양\s*이상|같거나\s*(?:그\s*)?이상|또는\s*이상|이상의\s*(?:성능|사양|제품)")
S_MAX_BRANDS = 3  # 요구 규격 브랜드가 이보다 많으면 부품 명세(BOM)로 보고 S 에서 뺀다


def single_designation(hits: list[Hit], texts: dict[str, str], title: str = "") -> list[Hit]:
    """S(단일 지정) 근거: 강제 표현은 없지만 규격서·사양서·시방서·내역서가 완제품 하나를 상표+모델로만 적은 경우.

    (a) 근거 문서가 spec·boq 이고 역할이 요구 규격(구성품 표·승인 목록·열거·예시·단가 출처 아님)
    (b) 같은 문서와 공고 전체에 동등 이상·참고용 문구가 없음(equiv False, 근거 문서에 REFERENCE_WORDS 없음)
    (c) 브랜드와 모델 번호가 함께 있고, 완제품 품목명에 걸림(부품 상표 제외)
    공공기관 여부는 등급이 아니라 발송 쪽 조건이다.
    """
    req = [h for h in hits if h.role == "requirement" and not h.model_only and h.doc_type not in ("regulation", "component_list")]
    if len({h.brand for h in req}) > S_MAX_BRANDS:
        return []
    out = []
    title_product = FINISHED.search(title or "")
    brands = {h.brand for h in req}
    if any(REFERENCE_WORDS.search(t) for n, t in texts.items() if classify_doc(n, t) in ("notice", "spec", "boq")):
        return []  # 공고문·규격서 어디든 동등 이상·참고 문구가 있으면 S 아님(holdout2 이후: 공고문의 동등 이상 확약 반영)
    for h in req:
        product = h.product
        if not product and title_product and len(brands) == 1 and h.doc_type in ("spec", "boq") and not COMPONENT.search(h.snippet):
            product = title_product.group(0)  # 규격서가 품목 하나뿐이고 품목명이 공고명에만 있는 경우(holdout2 이후 추가)
        in_title = h.doc_type == "title" and h.models
        if not in_title and (h.doc_type not in ("spec", "boq") or not h.models or not product):
            continue
        if h.equiv or h.compat or h.local_equiv:
            continue
        if REFERENCE_WORDS.search(texts.get(h.source, "")):
            continue
        out.append(h)
    return out


_ITEM_FAMILY = [("모니터", "디스플레이", "사이니지", "TV", "텔레비전"), ("노트북", "노트"), ("데스크", "컴퓨터", "PC", "워크스테이션"),
                ("냉난방기", "에어컨", "실외기", "실내기", "히트펌프", "가스열펌프", "GHP", "EHP", "공기조화기"), ("프로젝터", "빔")]


def _same_item(a: str, b: str) -> bool:
    a, b = a.upper(), b.upper()
    if a[:2] == b[:2]:
        return True
    return any(any(x.upper() in a for x in fam) and any(x.upper() in b for x in fam) for fam in _ITEM_FAMILY)


def _confidence(f: Finding, title: str, equiv_docs: set[str]) -> None:
    """등급과 별도로 신뢰도·사유·반대 신호를 매긴다. A·T 만 high 가 될 수 있다(자동 발송 기준)."""
    R, C = f.reasons, f.counter_signals
    if f.grade not in ("A", "T", "S", "P", "B"):
        f.confidence, f.confidence_score = "low", 0.0
        if f.grade == "M":
            R.append("경쟁제품인데 중소기업자간 경쟁·직접생산 요구 문구 없음")
            C.append("M 은 문구 부재에 근거한 의심 등급 — 사람이 확인")
        return
    core = [h for h in f.hits if h.role == "requirement" and not h.model_only and h.doc_type not in ("regulation", "component_list")]
    if f.grade == "P":
        core = [h for h in f.hits if h.model_only and h.role == "requirement"]
    if f.grade == "S":
        core = single_designation(f.hits, {}) or core
        R.append("강제 표현 없이 완제품 하나를 상표·모델로만 기재(동등 이상·참고 문구 없음): "
                 + ", ".join(sorted({f"{h.product} {h.brand} {'/'.join(h.models[:1])}" for h in core}))[:160])
    strong = [h for h in core if not h.equiv and not h.compat and (h.models or h.mandate)] or core
    score = 0.5
    brands = sorted({h.brand for h in strong})
    if f.grade == "T" or any(h.mandate and not h.local_equiv for h in strong):
        score += 0.2
        R.append("강제 표현('반드시'·'~에 한함'·'제품을 사용' 등)과 같은 문장")
    if any(h.models for h in strong):
        score += 0.1
        R.append("모델 번호까지 지정: " + ", ".join(sorted({m for h in strong for m in h.models})[:4]))
    if any(h.doc_type in ("spec", "boq", "notice") for h in strong):
        score += 0.1
        R.append("근거가 규격서·시방서·내역서·공고문 본문에 있음")
    if f.grade == "A" and any(classify_doc(s.split("] ")[0].lstrip("["), "") in ("notice", "spec") or "공고" in s for s in f.direct_prod_snippets):
        score += 0.05
        R.append("직접생산 확인 요구가 공고문·규격서에 있음")
    if len({h.source for h in strong}) >= 2:
        score += 0.05
        R.append("같은 지정이 여러 문서에 반복")
    if len(brands) == 1:
        R.append(f"단일 상표: {brands[0]}")
    # 반대 신호
    if any(h.local_equiv for h in strong):
        score -= 0.3
        C.append("같은 문장 근처에 '동등 이상' 문구")
    elif equiv_docs:
        score -= 0.15
        C.append("다른 위치에 문서 전체 동등 이상 조항: " + ", ".join(sorted(equiv_docs))[:120])
    if any(h.compat for h in strong):
        score -= 0.25
        C.append("기존 설비·호환·연동 문맥")
    if strong and all(h.doc_type == "outside" for h in strong):
        score -= 0.2
        C.append("근거가 사전규격·발주계획 첨부에만 있음(공고 본문 아님)")
    if strong and all(h.doc_type in ("other", "title") for h in strong):
        score -= 0.1
        C.append("근거 문서 종류를 알 수 없음")
    others = [h for h in f.hits if h.brand in brands and h.role != "requirement"]
    if others:
        score -= 0.1
        C.append("같은 상표가 다른 곳에서는 " + ", ".join(sorted({h.role_why or h.role for h in others}))[:120])
    if len(brands) >= 3:
        score -= 0.1
        C.append(f"여러 상표가 함께 언급({len(brands)}개)")
    if re.search(r"재공고|재입찰|긴급", title):
        C.append("재공고·긴급 공고(사유 확인 필요)")
    # high 의 구조 조건(day1 이후 재설계): 구매 품목 자체에 대한 지정이 같은 행·문장에서 확인될 것
    if f.grade in ("A", "T"):
        tp = FINISHED.search(title or "")
        link = [h for h in strong if h.product and h.doc_type in ("spec", "boq", "notice")
                and (h.product in (title or "") or (tp and _same_item(tp.group(0), h.product)))]
        if link:
            R.append("구매 품목(" + ", ".join(sorted({h.product for h in link})) + ")과 상표가 같은 행·문장에 연결")
        else:
            C.append("구매 품목명과 상표가 같은 행·문장에서 연결되지 않음(부품·대상 설비·규격 인용일 수 있음)")
    other_roles = {h.role for h in f.hits if h.role not in ("requirement",)}
    if f.grade in ("A", "T") and other_roles & {"target_equipment", "price_source", "component_maker"}:
        C.append("같은 공고에 대상 설비·단가 출처·구성품 표 언급이 섞여 있음")
    if C:
        score = min(score, 0.79)  # 반대 신호가 하나라도 있으면 high 금지
    if f.grade in ("B", "P"):
        score = min(score, 0.45)
        C.append("B·P 등급은 자동 발송 대상 아님")
    if f.grade == "S":
        score = min(score, 0.7)  # LLM 판정 없이는 자동 발송되지 않도록 최대 medium
        C.append("S(단일 지정)는 강제 표현이 없어 최대 medium — LLM 판정·사람 확인 필요")
    f.confidence_score = round(max(0.0, min(1.0, score)), 2)
    f.confidence = "high" if f.confidence_score >= 0.8 else "medium" if f.confidence_score >= 0.5 else "low"


# ---------------------------------------------------------------- M(경쟁제품인데 중소기업자간 경쟁 요구 없음)

# 우선구매 대상 등 판로지원법 시행령 제7조제1항제1호 예외
M_EXEMPT = re.compile(r"우수제품|우수조달|성능인증|신제품\s*인증|\bNEP\b|\bNET\b|혁신제품|기술개발제품|조합\s*추천"
                      # 다른 법률의 우선구매 대상(시행령 제7조제1항제1호) — holdout 전체를 본 뒤 추가(v3)
                      r"|중증\s*장애인\s*생산품|장애인\s*생산품\s*판매\s*시설|장애인\s*표준사업장|사회적\s*기업|사회적\s*협동조합|자활\s*기업|보훈\s*(?:단체|복지)"
                      # 특별한 사정의 사유 게시(시행령 제7조제1항제4호·제2항) — v3
                      r"|생산자가\s*1인|특정\s*사유서|중소기업자\s*간\s*경쟁\s*(?:입찰\s*)?(?:계약\s*)?예외\s*사유"
                      # 수의계약 사유 게시·신기술·특허 제품(시행령 제7조제1항제1호·제4호, 제2항) — day1 이후 추가
                      r"|환경\s*신기술|신기술\s*보유자|특허\s*(?:장치|제품|공법)|특정\s*제품\s*선정\s*심사")
# 중소기업자간 경쟁을 충족하는 다른 표현(판로지원법 시행령 제2조의2 소기업·소상공인 제한경쟁 등)
SME_ONLY = re.compile(r"소기업\s*(?:또는|및|·|ㆍ|,)\s*소상공인[^.\n]{0,40}(?:업체|자|에\s*한|이어야|제한)|중소기업자?\s*(?:만|로)\s*(?:제한|한정)"
                      # '소기업·소상공인확인서(…)를 소지한 업체' — 소액 수의견적 표준 자격 문구(week 표본 영광군 농기계 2건에서 놓침)
                      r"|소기업\s*[·ㆍ,․]?\s*소상공인\s*확인서[^.\n]{0,80}소지"
                      # '소기업(소상공인) 확인서를 소지한', 수의계약 사유 '(소기업, 소상공인)계약', '「소상공인기본법」 제2조에 따른 소상공인'
                      # — 2026-12-04 블라인드 표본 군산의료원·한국환경공단 오탐
                      r"|소기업\s*\(\s*소상공인\s*\)\s*확인서[^.\n]{0,80}소지"
                      r"|\(\s*소기업\s*[,·ㆍ]\s*소상공인\s*\)\s*(?:계약|제한|견적)"
                      r"|소기업\s*또는\s*「?\s*소상공인\s*기본법\s*」?[^.\n]{0,30}소상공인"
                      # '…에 따른 소기업 또는 「소상공인 보호 및 지원에 관한 법률」 제2조에 따른 소상공인으로' (돌봄교실 간식 2인견적)
                      r"|소기업\s*또는\s*「?\s*소상공인\s*보호[^」]{0,30}」[^.\n]{0,30}소상공인"
                      # 시행령 제2조의2 소기업·소상공인 자격, '제한경쟁(지역제한, 중소기업자)', '판로지원법 제2조에 의한 중소기업자로서'
                      # — 2026-12-02 블라인드 표본(서울대 로보틱스연구소, 인천 연수구 CCTV 저장장치)에서 놓침
                      r"|제\s*2\s*조의\s*2[^.\n]{0,40}소기업\s*(?:또는|및|·|ㆍ)\s*소상공인"
                      r"|제한\s*경쟁(?:\s*입찰)?\s*\([^)\n]{0,30}중소기업"
                      r"|판로\s*지원에?\s*관한\s*법률\s*제\s*2\s*조에?\s*(?:의한|따른)\s*중소기업자로서")
# M 이 아닌 구매 형태(공고명): 품목번호는 경쟁제품과 겹치지만 실제 구매 대상·계약 주체가 다른 경우 — week 표본에서 추가
M_NOT_GOODS = re.compile(r"공급\s*인증서|(?<![A-Za-z])REC(?![A-Za-z])|배출권")  # 재생에너지 공급인증서 등 무형 권리
M_PRIVATE_AGENT = re.compile(r"민간\s*대행|민간\s*보조|보조\s*사업자|(?:계약|입찰)\s*대행")  # 보조사업 대행: 실제 구매자는 민간
# 모든 공고에 붙는 공통 규정 문서(예외 문구를 일반론으로 담고 있어 M 예외 판단에서 뺀다)
# '관련규정_….7z' 처럼 나라장터가 붙이는 공통 규정 묶음도 같다(2026-12-06: 그 안의 품질관리 특수조건(조달청지침)의
# '성능인증' 일반론이 예외로 잡혀 M 1건을 놓침). 묶음 밖의 '…(조달청지침)' 특수조건은 공고마다 달라 남긴다.
GENERIC_RULE_DOC = re.compile(r"(?:^|/)(?:관련\s*)?규정_|일반\s*조건|계약\s*예규|집행\s*기준|연금\s*보험료|청렴\s*계약|입찰\s*유의서")
# 나라장터 '관련규정_{법}_수의({사유})_…' 묶음 이름의 사유. 묶음 안 지침 본문은 일반론이라 빼지만 이 사유는 공고의 실제 계약 방식이다.
RULE_BUNDLE = re.compile(r"(?:^|/)관련\s*규정_[^/]*?수의\s*\(([^)/]{1,30})\)")
BUNDLE_EXEMPT = re.compile(r"우수|성능\s*인증|신제품|\bNEP\b|\bNET\b|혁신|기술\s*개발|중증|장애인|사회적|보훈|특허|신기술")


def rule_bundle_exemption(docs) -> str:
    """관련규정 묶음 이름의 수의계약 사유가 경쟁제품 예외(우수제품·성능인증 등)면 그 사유. 아니면 ""."""
    for n, _ in docs or ():
        m = RULE_BUNDLE.search(n or "")
        if m and BUNDLE_EXEMPT.search(m.group(1)):
            return m.group(1)
    return ""


M_MIN_PRICE = 10_000_000
M_MIN_BODY = 5000


_HTML_TAG = re.compile(r"<[^>]+>")


def detail_restriction(detail: dict | None) -> dict:
    """나라장터 공고상세(표준 상세 dmItemMap)의 구조화 항목에서 참가 제한을 읽는다.

    반환: {"available": bool, "sme": 중소기업자간 경쟁·중소기업제품 제한 근거(없으면 ""), "mnftr": "Y"|"N"|None}
    낙찰방법 세부기준(scsbdMthdDtlsNm)은 00_공고상세.txt 에 적히지 않아 본문 검색으로는 보이지 않는다."""
    m = (detail or {}).get("dmItemMap") or {}
    if not m:
        return {"available": False, "sme": "", "mnftr": None}
    sme = ""
    dtl = str(m.get("scsbdMthdDtlsNm") or "")
    # WTO 예외 사유 '중소기업제품을 제조·구매하는 경우'는 협정 적용 제외 사유일 뿐 참가 제한이 아니다
    # (라벨 M 5건이 이 값을 가짐 — dev·week). 제한 근거로 쓰지 않는다.
    if "중소기업자간" in dtl:
        sme = "낙찰 세부기준: " + dtl[:40]
    else:
        for k in ("bulkBidPrqfGuidCn", "bulkPbancGuidCn", "bulkSbmsnDocCn", "mnftrItemLmtCn"):
            t = _HTML_TAG.sub(" ", html_unescape(str(m.get(k) or "")))
            hit = re.search(r"중소기업자\s*간\s*경쟁|직접\s*생산\s*확인", t)
            if hit:
                sme = f"공고상세 {k}: " + t[max(0, hit.start() - 20): hit.end() + 20].strip()
                break
    mn = m.get("mnftrItemLmtYn")
    return {"available": True, "sme": " ".join(sme.split()), "mnftr": mn if mn in ("Y", "N") else None}


def html_unescape(s: str) -> str:
    import html

    return html.unescape(html.unescape(s))


# 게시된 수의계약 사유 중 판로지원법 시행령 제7조의 예외(우선구매 대상·생산자 1인·특별한 사정)로 볼 수 있는 내용.
# 예전에는 '수의계약 사유:' 게시만으로 예외로 봤는데, 소액(국가 시행령 제26조제1항제5호)처럼 예외가 아닌 사유가
# 대부분이었다(2026-12-02 블라인드 표본 2건, recall 표본 1건).
SUUI_REASON = re.compile(r"수의\s*계약\s*사유\s*[:：]\s*([^\n]{0,200})")
SUUI_EXCEPTION = re.compile(r"특허|실용신안|1인|생산자|독점|유일|우수\s*(?:조달)?\s*제품|성능\s*인증|혁신|신기술|신제품|기술\s*개발|NEP|NET"
                            r"|호환|동일\s*(?:규격|제품|모델)|기존\s*(?:설비|장비|시스템|제품)|추가\s*구매|증설|작품|예술"
                            r"|장애인|사회적\s*(?:기업|협동조합)|자활|보훈|재해|긴급|비상|국가\s*안보|보안"
                            # 경쟁 불성립(국가 시행령 제26조제1항제2호, 지방 시행령 제25조제1항제4호)
                            r"|제\s*26\s*조\s*제?\s*1\s*항\s*제?\s*2\s*호|제\s*25\s*조\s*제?\s*1\s*항\s*제?\s*4\s*호|경쟁이?\s*성립"
                            # 다른 법률이 수의계약을 허용한 중소기업제품(판로지원법 시행령 제7조제1항제1호, 운영요령 제12조제1항):
                            # 국가 시행령 제26조제1항제3호(성능인증·우수조달 등)·제4호(보훈·장애인 생산시설 등),
                            # 지방 시행령 제25조제1항제6호(나목 농공단지, 다목 특별지원지역, 라목 인증 제품 등).
                            # 예전엔 농공단지를 예외가 아니라고 봤으나 조문 확인 결과 예외다(2026-12-04, law.go.kr 현행본)
                            r"|농공\s*단지|새마을\s*공장|특별\s*지원\s*지역"
                            r"|제\s*26\s*조\s*제?\s*1\s*항\s*제?\s*[34]\s*호|제\s*25\s*조\s*제?\s*1\s*항\s*제?\s*6\s*호")


def suui_exception(body: str) -> str:
    """게시된 수의계약 사유가 경쟁제품 예외로 볼 수 있는 내용이면 그 사유(앞 60자), 아니면 ""."""
    for m in SUUI_REASON.finditer(body or ""):
        reason = m.group(1).strip()
        if SUUI_EXCEPTION.search(reason):
            return reason[:60]
    return ""


def m_candidate(f: Finding, comp: list[str], price: float, body: str, title: str = "",
                inst: dict | None = None, detail: dict | None = None,
                docs: list[tuple[str, str]] | None = None) -> tuple[bool, str]:
    """M 등급 여부와 사유. cli.py 의 기존 규칙 + 기관 유형(g2b.institution.classify 결과 inst).

    inst["public"] is False(사립대·민간기업·사회복지법인 등)이면 판로지원법 적용 대상이 아니므로 M에서 뺀다.
    inst["public"] is None 이면 M을 유지하되 사유에 '기관 유형 확인 필요'를 남긴다.
    """
    if f.grade != "-" or not comp:
        return False, ""
    if f.direct_prod:
        return False, ""
    # '제조물품으로 제한'(경쟁입찰참가자격 등록 업종)은 직접생산 확인이 아니다(scope.py 와 같은 기준).
    # 예전에는 M 에서 뺐다 — 2026-12-02 블라인드 표본 컨테이너하우스 수의시담을 이 때문에 놓침.
    st = detail_restriction(detail)
    if st["sme"]:  # 첨부에 문구가 없어도 공고상세 구조 항목이 중기간 경쟁·직접생산 확인을 걸었다
        return False, "중소기업자간 경쟁·직접생산 확인(" + st["sme"][:60] + ")"
    if SME_ONLY.search(body):
        return False, "소기업·소상공인(중소기업자) 제한경쟁 문구 있음"
    if M_NOT_GOODS.search(title or ""):
        return False, "물품이 아닌 권리(공급인증서 등) 구매 — 품목번호만 경쟁제품과 겹침"
    if M_PRIVATE_AGENT.search(title or ""):
        return False, "보조사업 민간대행·계약대행 — 실제 구매자는 민간 보조사업자"
    il = item_list_purchase(title or "")
    if il:
        return False, "다품목 식자재·의약품 등 품목표 — 대표 품목번호만 경쟁제품(" + il[:40] + ")"
    # 판로지원법 시행령 제10조: 직접생산 확인은 추정가격 1천만 원 이상 계약. 0 은 '미상'(공고상세에 금액 없음)으로 보고 막지 않는다
    if 0 < price < M_MIN_PRICE:
        return False, f"추정가격 {price:,.0f}원 < {M_MIN_PRICE:,}원"
    short = len(body) < M_MIN_BODY
    if short and not st["available"]:
        return False, "첨부 본문이 짧아 판단 불가"
    # 본문이 짧아도 공고상세 구조 항목을 읽을 수 있고 중기간 경쟁·직접생산 확인이 없으면 M 후보로 둔다(검토용).
    # recall 표본: 첨부 없는 경쟁제품 수의시담 7건을 놓쳤다(2026-12-02). 제조물품 등록 제한(mnftr=Y)은
    # 직접생산 확인이 아니므로 막지 않는다(블라인드 표본 컨테이너하우스).
    # 예외 문구는 이 공고의 문서에서만 찾는다. 규정·일반조건(물품계약 일반조건 등)은 우수제품·신제품·특허·생산자 1인 같은
    # 말을 일반론으로 늘어놓아 모든 공고를 예외로 만들었다(2026-12-04 표본 서울시의회 책상·의자 수의시담을 놓침).
    # 특수조건·유의사항·안내문은 공고마다 다른 내용(우수제품 추가특수조건, 중증장애인생산품 지정서 제출 등)이라 남기고,
    # 나라장터가 붙이는 공통 규정(파일명 '규정_…')과 일반조건·예규·집행기준만 뺀다.
    ex_body = body if docs is None else " ".join(t for n, t in docs if t and not GENERIC_RULE_DOC.search(n))
    if M_EXEMPT.search(ex_body):
        return False, "우선구매 대상 등 예외 문구"
    bundle = rule_bundle_exemption(docs)
    if bundle:
        return False, f"수의계약 사유가 경쟁제품 예외에 해당할 수 있음(관련규정 묶음 '{bundle}')"
    ex = suui_exception(ex_body)
    if ex:
        return False, f"수의계약 사유가 경쟁제품 예외에 해당할 수 있음({ex})"
    # '가상입찰'(종합쇼핑몰 납품업체 선정)·'중기간 제한 완화'(유찰 뒤 재공고)도 같은 예외 — 2026-12-04 블라인드 표본
    if re.search(r"재공고|재입찰|가상\s*입찰|제한\s*완화", title) or SKIP_TITLE.search(title):
        return False, "재공고·단가계약 등 예외"
    if inst is not None and inst.get("public") is False:
        return False, f"판로지원법 적용 대상 아님: {inst.get('kind')} — {inst.get('reason')}"
    note = ("; 추정가격 미상 — 1천만 원 이상인지 확인 필요" if not price else "") + (
        "; 첨부 원문이 짧음 — 공고상세 구조 항목(중기간 경쟁·직접생산 확인 없음)으로 판단, 견적 요청서 등 원문 확인 필요"
            if short else "")
    if inst is not None:
        if inst.get("public") is None:
            return True, f"경쟁제품 {', '.join(comp)}; 기관 유형 확인 필요({inst.get('kind')})" + note
    return True, f"경쟁제품 {', '.join(comp)}; 중소기업자간 경쟁·직접생산 요구 문구 없음" + note


# ---------------------------------------------------------------- 사전규격(PS-…) 조정

PRESPEC_CUE = re.compile(r"제품\s*명|모델\s*명?|장비\s*명|품\s*명\s*[:：]")


def prespec_adjust(f: Finding, comp: list[str] | None = None) -> Finding:
    """사전규격 공개 문서용 조정. 사전규격에는 공고문(직접생산 요구)이 아직 없어 A 가 원천적으로 나오지 않으므로
    T·S 를 주 대상으로 삼고, 강제 표현·모델 번호가 없어도 '제품명: ○○ …'처럼 규격서가 상표 제품을 지정한 경우를 S 후보(low)로 올린다.
    경쟁제품 품목이면 사유에 적는다(경쟁제품 규격의 특정 상표 — 중소기업 제품 배제 우려)."""
    if f.grade not in ("-", "C"):
        return f
    req = [h for h in f.hits if h.role == "requirement" and not h.model_only and h.doc_type in ("spec", "boq")
           and not h.equiv and not h.compat and not h.local_equiv]
    pick = [h for h in req if h.models or h.product or PRESPEC_CUE.search(h.snippet)]
    if not pick or len({h.brand for h in req}) > S_MAX_BRANDS:
        return f
    f.grade = "S"
    f.confidence, f.confidence_score = "low", min(f.confidence_score or 0.4, 0.4)
    f.reasons.append("사전규격: 규격서가 특정 상표 제품을 지정(" + ", ".join(sorted({h.brand for h in pick})) + ")"
                     + (f" — 경쟁제품 {', '.join(comp)}" if comp else ""))
    f.counter_signals.append("사전규격 단계(공고 전) — 본공고에서 바뀔 수 있음, 사람 확인")
    return f
