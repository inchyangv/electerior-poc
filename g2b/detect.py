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
    return {"brands": brands, "brand_exclude": raw.get("brand_exclude") or {},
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
MODEL_STOP = re.compile(r"^(?:KS|ISO|IEC|KC|IP|USB|HDMI|DDR|SSD|HDD|LED|FHD|UHD|AC|DC|CAT|RS|A|B|M|PM|NO|TEL|FAX)-?\d+$", re.I)
EQUIV = re.compile(r"동등\s*(?:품|이상|수준)|동급\s*이상|동등\s*또는|이와\s*동등|상당\s*품|or\s+equal", re.I)
# 브랜드 언급이 규격 지정이 아닌 문맥(참여 제한 안내, 호환 대상 기존 설비 등)
BENIGN = re.compile(RULES["false_positive"]["benign"])
# 브랜드를 강제하는 표현(모델명이 없어도 지정으로 본다)
MANDATE = re.compile(r"반드시|정품|순정|에\s*한함|한하여|로\s*한정|지정\s*제품|제품으로\s*납품|제품을\s*사용")
# 제조업체로 입찰을 제한한 공고(나라장터 상세의 '제조여부' 항목)
MFG_ONLY = re.compile(r"제조물품으로\s*제한")
COMPAT = re.compile(r"호환|연동|기존|기설치|기\s*설치|운영\s*중|사용\s*중|증설|확장")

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


@dataclass
class Finding:
    direct_prod: bool = False
    direct_prod_snippets: list[str] = field(default_factory=list)
    mfg_only: bool = False
    hits: list[Hit] = field(default_factory=list)
    grade: str = "-"

    m_reason: str = ""  # M 판정 또는 제외 사유(m_candidate 결과)

    @property
    def brands(self) -> list[str]:
        return sorted({h.brand for h in self.hits if not h.model_only})

    @property
    def model_hits(self) -> list[Hit]:
        return [h for h in self.hits if h.model_only]


def _snip(text: str, a: int, b: int, pad: int = WINDOW) -> str:
    s = text[max(0, a - pad) : min(len(text), b + pad)]
    return re.sub(r"\s+", " ", s).strip()


def find_direct_prod(text: str) -> list[str]:
    out = []
    for m in DIRECT_PROD.finditer(text):
        ctx = text[m.start() : m.end() + 40]
        if NEGATION.search(ctx):
            continue
        out.append(_snip(text, m.start(), m.end(), 60))
        if len(out) >= 5:
            break
    return out


def find_brand_hits(text: str, source: str = "") -> list[Hit]:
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
            hits.append(
                Hit(
                    brand=brand,
                    matched=m.group(0),
                    models=models[:4],
                    equiv=bool(EQUIV.search(ctx)),
                    local_equiv=bool(EQUIV.search(ctx)),
                    compat=bool(COMPAT.search(ctx)),
                    mandate=bool(MANDATE.search(text[max(0, m.start() - 30) : m.end() + 40])),
                    snippet=_snip(text, m.start(), m.end()),
                    source=source,
                )
            )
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
    model_only = [h for h in hits if h.model_only]
    hits = [h for h in hits if not h.model_only]
    # T: 제한 여부와 무관하게 특정 상표를 강제(동등 이상·호환 문맥 없음)
    forced = any(h.mandate and not h.local_equiv and not h.compat for h in hits)
    if not direct_prod or not hits:
        if forced:
            return "T"
        if direct_prod and any(not h.equiv and not h.compat for h in model_only):
            return "P"
        return "-"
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
# 문서 전체에 적용되는 동등 이상 허용 조항
DOC_EQUIV = re.compile(
    r"(?:모델명?|제조사|상표|사양|내역서|시방서)[^.\n]{0,60}(?:참고용|동등\s*이상|동급\s*이상)|동등\s*(?:규격\s*)?이상[^.\n]{0,20}(?:납품|제품이어야|인정)"
)
# 브랜드명이 들어간 장소·건물 이름
VENUE = re.compile(RULES["false_positive"]["venue"])


def analyze(docs: list[tuple[str, str]], title: str = "") -> Finding:
    """docs: (출처 이름, 텍스트) 목록 — 한 공고의 공고문·규격서·내역서 전체."""
    f = Finding()
    for source, text in docs:
        if not text:
            continue
        dp = [] if BOILERPLATE_DOC.search(source) else find_direct_prod(text)
        if dp:
            f.direct_prod = True
            f.direct_prod_snippets += [f"[{source}] {s}" for s in dp[:2]]
        if MFG_ONLY.search(text):
            f.mfg_only = True
        f.hits += find_brand_hits(text, source)
        if source != "공고명":
            f.hits += find_model_only(text, source)
    if any(DOC_EQUIV.search(t) for _, t in docs if t):
        for h in f.hits:
            h.equiv = True
    f.grade = "-" if SKIP_TITLE.search(title) else grade(f.direct_prod or f.mfg_only, f.hits)
    return f


# ---------------------------------------------------------------- M(경쟁제품인데 중소기업자간 경쟁 요구 없음)

# 우선구매 대상 등 판로지원법 시행령 제7조제1항제1호 예외
M_EXEMPT = re.compile(r"우수제품|우수조달|성능인증|신제품\s*인증|\bNEP\b|\bNET\b|혁신제품|기술개발제품|조합\s*추천")
M_MIN_PRICE = 10_000_000
M_MIN_BODY = 5000


def m_candidate(f: Finding, comp: list[str], price: float, body: str, title: str = "",
                inst: dict | None = None) -> tuple[bool, str]:
    """M 등급 여부와 사유. cli.py 의 기존 규칙 + 기관 유형(g2b.institution.classify 결과 inst).

    inst["public"] is False(사립대·민간기업·사회복지법인 등)이면 판로지원법 적용 대상이 아니므로 M에서 뺀다.
    inst["public"] is None 이면 M을 유지하되 사유에 '기관 유형 확인 필요'를 남긴다.
    """
    if f.grade != "-" or not comp:
        return False, ""
    if f.direct_prod or f.mfg_only:
        return False, ""
    if price < M_MIN_PRICE:
        return False, f"추정가격 {price:,.0f}원 < {M_MIN_PRICE:,}원"
    if len(body) < M_MIN_BODY:
        return False, "첨부 본문이 짧아 판단 불가"
    if M_EXEMPT.search(body):
        return False, "우선구매 대상 등 예외 문구"
    if re.search(r"재공고|재입찰", title) or SKIP_TITLE.search(title):
        return False, "재공고·단가계약 등 예외"
    if inst is not None:
        if inst.get("public") is False:
            return False, f"판로지원법 적용 대상 아님: {inst.get('kind')} — {inst.get('reason')}"
        if inst.get("public") is None:
            return True, f"경쟁제품 {', '.join(comp)}; 기관 유형 확인 필요({inst.get('kind')})"
    return True, f"경쟁제품 {', '.join(comp)}; 중소기업자간 경쟁·직접생산 요구 문구 없음"
