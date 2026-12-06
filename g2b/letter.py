"""탐지 결과 → 시정 요청 공문 초안.

  python -m g2b letter <공고번호-차수> [--to agency|sme|both]

출력(이 모듈은 보내지 않는다 — 발송은 review 승인 후 사람이, 또는 g2b/send.py 가 정책에 따라):
  data/letters/<공고번호-차수>/
    letter_agency.md / letter_agency.docx    수요기관 송부용
    letter_sme.md / letter_sme.docx          지방중소벤처기업청 신고용(--to sme|both)
    review.md                                검토 메모(공문에 넣지 않음)
    attachments/                             인용한 첨부 원본 사본(ZIP 안의 파일은 꺼내서)

발신 명의·담당자·연락처·회신 기한·문서번호는 config.toml 에서 읽고, 없으면 빈칸으로 둔다.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config as _config
from . import grades as G

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT = DATA / "letters"
RAW = DATA / "raw"
DETAIL = DATA / "detail"
NOTICES = DATA / "notices.jsonl"

# 유형별 근거 조문 (국가법령정보센터 원문 대조: data/law/) — 원문 대조를 마친 문구이므로 고치지 않는다.
LAW = {
    "brand": (
        "「(계약예규) 정부 입찰·계약 집행기준」 제5조제4항제5호",
        "계약담당공무원은 \"물품의 제조·구매입찰시 부당하게 특정상표 또는 특정규격 또는 모델을 지정하여 입찰에 부치는 경우\"와 같이 "
        "경쟁참가자의 자격을 제한하여서는 아니 됩니다.",
    ),
    "brand_local": (
        "「지방자치단체 입찰 및 계약집행기준」 중 '계약담당자 주의사항'",
        "\"입찰공고나 설계서(도면·시방서·물량내역서·현장설명서)·규격서·사양서 등에 부당하게 특정 규격·모델·상표 등을 지정하여 "
        "입찰에 부치거나 계약을 하고 품질·성능 면에서 동등 이상의 물품을 납품하더라도 이를 인정하지 아니하는 사례\"가 발생하지 않도록 하여야 합니다.",
    ),
    "direct": (
        "「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제9조제1항",
        "공공기관의 장은 중소기업자간 경쟁의 방법으로 제품조달계약을 체결하려면 그 중소기업자의 직접생산 여부를 확인하여야 합니다. "
        "직접생산 확인을 받은 중소기업이 타사 완제품을 납품하면 같은 법 제11조제2항제3호에 따라 직접생산 확인이 취소됩니다.",
    ),
    "pps": (
        "「전자조달의 이용 및 촉진에 관한 법률」 제13조제2항",
        "조달청장은 전자조달시스템 또는 자체전자조달시스템을 이용한 수요기관의 입찰 공고 또는 계약 사항에 관계 법령 해석의 오류 등 "
        "잘못이 있음을 인지한 경우 해당 수요기관의 장 또는 계약담당자에게 이에 대한 수정 또는 변경을 요청할 수 있습니다.",
    ),
    "compete": (
        "「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제7조제1항",
        "공공기관의 장은 경쟁제품에 대하여는 대통령령으로 정하는 특별한 사유가 없으면 중소기업자만을 대상으로 하는 제한경쟁 또는 "
        "중소기업자 중에서 지명경쟁 입찰에 따라 조달계약을 체결하여야 합니다.",
    ),
}

TYPE_BY_GRADE = {
    "A": ("직접생산(제조) 제한 공고의 특정 상표·모델 지정", ["brand", "direct"]),
    "T": ("특정 상표·모델 지정", ["brand"]),
    "S": ("특정 상표·모델 단일 지정", ["brand"]),
    "B": ("특정 상표·모델 기재(동등 이상 허용 문구 있음)", ["brand", "direct"]),
    "M": ("중소기업자간 경쟁제품에 대한 경쟁입찰·직접생산 확인 미적용", ["compete", "direct"]),
}


LOCAL_AGENCY = re.compile(r"특별시|광역시|특별자치|[가-힣]{1,4}도(?:\s|$)|[가-힣]+(?:시|군|구)(?:\s|$)|교육청|교육지원청|학교|시설관리공단|도시공사")


def is_local(meta_or_agency, detail: dict | None = None) -> bool:
    """지방계약 적용 기관인지. institution.is_local(meta, detail) 이 있으면 그것, 없으면 기관명 규칙."""
    try:
        from . import institution

        return bool(institution.is_local(meta_or_agency, detail))
    except (ImportError, AttributeError):
        pass
    name = meta_or_agency if isinstance(meta_or_agency, str) else (meta_or_agency.get("dminsttNm") or meta_or_agency.get("ntceInsttNm") or "")
    return bool(LOCAL_AGENCY.search(name or ""))


def hit_tag(h: dict) -> str:
    """인용 표기: '(브랜드) 모델' — 모델 단독 지정은 브랜드 대신 '모델 지정'."""
    models = ", ".join((h.get("models") or [])[:2])
    if h.get("model_only") or h.get("brand") == "(모델단독)":
        return f"모델 지정 {models}".strip()
    return (f"{h.get('brand', '')}" + (f" {models}" if models else "")).strip() or "원문 인용"


# ---------------------------------------------------------------- 입력 보조


def load_detail(nid: str) -> dict:
    p = DETAIL / f"{nid}.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_notice(nid: str) -> dict:
    if not NOTICES.exists():
        return {}
    out = {}
    for line in NOTICES.read_text().splitlines():
        if not line.strip():
            continue
        try:
            j = json.loads(line)
        except json.JSONDecodeError:
            continue
        if f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}" == nid:
            out = j  # 같은 공고가 여러 줄이면 마지막 줄
    return out


def regime(meta: dict, detail: dict | None = None) -> tuple[bool, str]:
    """(지방계약 여부, 판단 근거). institution.classify → 상세의 적용법령(lcrtTyNm) → 기관명 규칙 순."""
    detail = detail or {}
    try:
        from . import institution  # 파싱·탐지 묶음이 만드는 모듈(없을 수 있음)

        r = institution.classify(meta, detail)
        if r and r.get("regime") in ("국가", "지방"):
            return r["regime"] == "지방", f"기관 판정 모듈: {r.get('kind', '')} {r.get('reason', '')}".strip()
    except (ImportError, AttributeError):
        pass
    except Exception as e:  # noqa: BLE001 — 판정 모듈 오류가 공문 생성을 막지 않게
        print(f"경고: institution.classify 실패 ({type(e).__name__}: {e}) — 기존 규칙 사용")
    law = clean_html((detail.get("dmItemMap") or {}).get("lcrtTyNm"))
    if "지방" in law:
        return True, f"공고 상세의 적용 법령 '{law}'"
    if "국가" in law:
        return False, f"공고 상세의 적용 법령 '{law}'"
    agency = meta.get("dminsttNm") or meta.get("ntceInsttNm") or ""
    return bool(LOCAL_AGENCY.search(agency)), "기관명으로 추정"


def clean_html(s) -> str:
    if s is None:
        return ""
    import html

    s = html.unescape(html.unescape(str(s)))
    return re.sub(r"<[^>]+>", "", s).strip()


def contact(nid: str, notice: dict | None = None, detail: dict | None = None) -> dict:
    """수요기관 담당(부서·담당자·전화·이메일)과 공고 담당(pbanc).

    notices.jsonl 의 contact(수집 묶음) → browser.contact_from_detail(상세) → 상세의 공고 담당자 순.
    반환: {inst, dept, name, tel, fax, email, pbanc: {inst, dept, name, tel}}
    """
    notice = notice if notice is not None else load_notice(nid)
    detail = detail if detail is not None else load_detail(nid)
    keys = ("inst", "dept", "name", "tel", "fax", "email")
    out = {k: "" for k in keys}
    out["pbanc"] = {}
    c = (notice or {}).get("contact")
    if not (isinstance(c, dict) and any(c.get(k) for k in keys)) and detail:
        try:
            from .browser import contact_from_detail

            c = contact_from_detail(detail)
        except Exception:  # noqa: BLE001 — 수집 모듈이 없거나 형식이 달라도 공문은 만든다
            c = None
    if isinstance(c, dict):
        for k in keys:
            out[k] = clean_html(c.get(k))
        if isinstance(c.get("pbanc"), dict):
            out["pbanc"] = {k: clean_html(v) for k, v in c["pbanc"].items()}
    elif isinstance(c, str) and c.strip():
        out["dept"] = c.strip()
    if not any(out[k] for k in keys) and not out["pbanc"]:
        m = detail.get("dmItemMap") or {}
        out["pbanc"] = {"inst": clean_html(m.get("pbancInstUntyGrpNm")), "dept": clean_html(m.get("pbancPicDeptNm")),
                        "name": clean_html(m.get("pbancPicNm")), "tel": clean_html(m.get("pbancPicTlphNo"))}
    for d in (out, out["pbanc"]):
        for k in ("tel", "fax"):
            if d.get(k) in ("-", "--"):
                d[k] = ""
    return out


def contact_lines(ci: dict, agency: str = "") -> list[str]:
    """공문 수신처 아래 '참조' 줄."""
    def fmt(d):
        who = " ".join(x for x in (d.get("inst"), d.get("dept"), d.get("name")) if x)
        extra = ", ".join(x for x in (f"☎ {d['tel']}" if d.get("tel") else "", d.get("email") or "") if x)
        return who + (f" ({extra})" if extra and who else "")
    L = []
    if any(ci.get(k) for k in ("dept", "name", "tel", "email")):
        L.append(f"참조  수요기관 담당 {fmt(ci)}")
    pb = ci.get("pbanc") or {}
    if any(pb.get(k) for k in ("dept", "name", "tel")) and (pb.get("inst") != ci.get("inst") or not L):
        L.append(f"참조  공고 담당 {fmt(pb)}")
    return L


OUTSIDE = re.compile(r"^(사전규격|발주계획)")


def source_note(src: str) -> str:
    """공고 밖 첨부(사전규격·발주계획)면 표시할 꼬리말."""
    m = OUTSIDE.match(src or "")
    return f" ※ {m.group(1)} 단계 첨부(공고 본문 아님)" if m else ""


def _quotes(v: dict, limit: int = 4) -> list[dict]:
    from .evidence import quotes

    return quotes(v, limit)


_DP = re.compile(r"^\[(.+?\.(?:hwpx?|pdf|xlsx?|docx?|txt|zip|pptx?|hml))\] (.*)$", re.S | re.I)


def _direct_quote(v: dict) -> tuple[str, str] | None:
    from .scope import direct_quotes

    return next(iter(direct_quotes(v)), None)


def cited_sources(v: dict) -> list[str]:
    """공문에 인용한 파일 이름(중복 제거, 순서 유지)."""
    out = []
    dq = _direct_quote(v)
    if dq:
        out.append(dq[0])
    out += [h.get("source", "") for h in _quotes(v)] if v.get("grade") != "M" else []
    return [s for i, s in enumerate(out) if s and s not in out[:i] and s not in ("공고명", "공고문")]


# ---------------------------------------------------------------- 공문 서식(기안문·시행문)
#
# 「행정업무의 운영 및 혁신에 관한 규정 시행규칙」 별지 제1호서식(기안문, 시행문 겸용 — 규칙 제9조제1항)을 따른다.
# 요소별 근거와 이 도구의 처리는 docs/공문서식.md, 원문은 data/law/행정업무규정*.
#
#   두문  행정기관명(가운데) / 수신  수신자명(처리할 보조기관) / (경유)             규칙 제4조제2항
#   본문  제목 / 내용(항목 1. 가. 1) 가) (1) (가) ① ㉮) / 붙임 / "끝."           규칙 제2조제1항, 제4조제3항~제5항
#   결문  발신명의(+직인생략 등) / 기안자·검토자·결재권자 / 협조자 /                규칙 제4조제6항
#         시행 문서번호(시행일)  접수 / 우 우편번호 주소 / 홈페이지 /
#         전화번호 팩스번호 / 전자우편 / 공개 구분
#
# 텍스트(letter_*.md, 이메일 본문)는 아래 구분선으로 두문·본문·결문을 나누고, write_docx 가 그 구조를 읽어 DOCX 로 옮긴다.

_ITEM = "가나다라마바사아자차카타파하"
RULE = "─" * 40          # 두문과 본문, 결문 끝의 가는 선(별지 제1호서식)
RULE_THICK = "━" * 40    # 발신명의 아래, 결문 위의 굵은 선(별지 제1호서식)
_COLSEP = "    "         # 결문 한 줄에 여러 칸(기안자·검토자·결재권자, 시행·접수)을 둘 때의 구분

# config.toml 의 [sender]/[letter] 에 새로 둔 서식 항목. g2b/config.py 의 dataclass 에 아직 없는 항목은
# config 파일(cfg.path)을 직접 읽어 가져온다(config.py 에 필드가 생기면 그 값을 우선한다).
LETTER_DEFAULTS = {
    "sender": {"postcode": "", "homepage": "", "position": ""},
    "letter": {"seal_mark": "", "show_signers": True, "signers": [], "cooperators": [], "show_receipt": True,
               "disclosure": "", "slogan": "", "font": "맑은 고딕", "recipient_dept": ""},
}


def letter_options(cfg: _config.Config | None) -> dict:
    """서식 항목: {"sender": {...}, "letter": {...}} — dataclass 속성 → config 파일 원문 → 기본값 순."""
    raw = {}
    path = getattr(cfg, "path", "") if cfg else ""
    if path:
        try:
            import tomllib

            raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
    out = {}
    for sec, defaults in LETTER_DEFAULTS.items():
        obj = getattr(cfg, sec, None) if cfg else None
        rs = raw.get(sec) if isinstance(raw.get(sec), dict) else {}
        d = {}
        for k, dv in defaults.items():
            val = getattr(obj, k, None) if obj is not None and hasattr(obj, k) else rs.get(k, dv)
            if isinstance(dv, bool):
                val = val if isinstance(val, bool) else dv
            elif isinstance(dv, list):
                val = [str(x).strip() for x in val if str(x).strip()] if isinstance(val, list) else dv
            else:
                val = str(val or "").strip()
            d[k] = val
        out[sec] = d
    return out


def fmt_date(d: date) -> str:
    """영 제7조제5항: 연·월·일 글자 생략, 온점 — 예) 2026. 11. 30."""
    return f"{d.year}. {d.month}. {d.day}."


def targets_for(grade: str, cfg: _config.Config | None = None) -> tuple:
    """만들 초안 종류. report(기본): 조달청 신고서 + 기관 공문(선택용) + M 이면 지방중기청 신고서."""
    route = getattr(getattr(cfg, "letter", None), "route", "report") if cfg is not None else "report"
    base = ("pps", "agency") if route == "report" else ("agency",)
    return base + (("sme",) if grade == "M" else ())


def pps_form(nid: str, v: dict, cfg: _config.Config, letter_text: str) -> str:
    """조달청 수요기관 불법부당 신고센터(자체조달 불법사항 신고) 웹 양식에 붙여 넣을 평문.
    양식: https://cocp.g2b.go.kr:8643/unfair/dclrt2/dclrtIndvdlInfoCheck.do?srchDecType=0006&srchUnfairTyCd=4002
    (휴대전화·공동인증서 본인인증 뒤 입력 — 자동 제출하지 않는다)"""
    m = v.get("meta") or {}
    no, order = nid.rsplit("-", 1)
    body = letter_text.split(RULE, 1)[1] if RULE in letter_text else letter_text
    body = body.split("  끝.")[0].strip() + "  끝."
    s = cfg.sender
    return "\n".join([
        "■ 조달청 수요기관 불법부당 신고센터 — 자체조달 불법사항 신고(실명)",
        "  양식: https://cocp.g2b.go.kr:8643/unfair/dclrt2/dclrtIndvdlInfoCheck.do?srchDecType=0006&srchUnfairTyCd=4002",
        "  본인인증(휴대전화·범용공동인증서) 뒤 아래 내용을 붙여 넣고, 증거로 letter_pps.docx 와 attachments/ 의 근거 파일을 첨부한다.",
        "  우편·방문: 대전광역시 서구 청사로 189 3동 조달청 구매협력과장(정해진 서식 사용), 문의 070-4056-7692",
        "",
        f"[신고인] {s.org or '(기관·단체명)'} / {s.name or '(대표자)'} / 담당 {s.person or '(성명)'} / {s.phone or '(전화)'} / {s.email or '(이메일)'} / {s.address or '(주소)'}",
        f"[신고 대상 기관] {m.get('dminsttNm') or ''} (공고기관: {m.get('ntceInsttNm') or ''})",
        f"[공고번호] {no} (차수 {order})",
        f"[공고명] {m.get('bidNtceNm') or ''}",
        f"[제목] 수요기관 자체조달 불법사항 신고 — {m.get('bidNtceNm') or ''}",
        "[신고 내용]",
        body,
        "",
    ])


def draft_fingerprint(v: dict, cfg: _config.Config) -> str:
    from dataclasses import asdict
    from . import evidence

    return evidence.fingerprint(v, {"sender": asdict(cfg.sender), "letter": asdict(cfg.letter), "format": letter_options(cfg)})


def fmt_dt(s) -> str:
    """'20261127184142' / '2026-11-27 18:41:42' → '2026. 11. 27. 18:41'(영 제7조제5항, 24시각제). 못 읽으면 원문."""
    s = clean_html(s)
    m = re.match(r"^(\d{4})\D?(\d{1,2})\D?(\d{1,2})(?:\D*(\d{1,2})\D?(\d{2}))?", s)
    if not m:
        return s
    y, mo, d, hh, mm = m.groups()
    out = f"{int(y)}. {int(mo)}. {int(d)}."
    return out + (f" {int(hh):02d}:{mm}" if hh is not None else "")


def fmt_tel(s: str) -> str:
    """편람 작성방법 10: '전화번호(지역번호)' — 02-000-0000 → (02)000-0000."""
    s = (s or "").strip()
    m = re.match(r"^\(?(0\d{1,2})\)?[-\s]?(\d{3,4}-?\d{4})$", s)
    return f"({m.group(1)}){m.group(2)}" if m else s


_HEAD_RULES = [  # 수신자명: 기관명 → 기관의 장 직위(편람 '수신자의 표시' 나) — 맞지 않으면 review 에서 고친다
    (r"교육지원청$", lambda a: a + " 교육장"),
    (r"교육청$", lambda a: a[:-3] + "교육감"),
    (r"(특별시|광역시|특별자치시)$", lambda a: a + "장"),
    (r"(특별자치도|도)$", lambda a: a + "지사"),
    (r"시$", lambda a: a + "장"),
    (r"군$", lambda a: a + "수"),
    (r"구$", lambda a: a + "청장"),
    (r"위원회$", lambda a: a + "위원장"),
    (r"부$", lambda a: a + "장관"),
    (r"(처|청)$", lambda a: a + "장"),
    (r"공사$", lambda a: a + " 사장"),
    (r"공단$", lambda a: a + " 이사장"),
    (r"대학교$", lambda a: a + " 총장"),
    (r"(학교|원|관|센터|연구소|사업소|소|단|회)$", lambda a: a + "장"),
]


def agency_head(agency: str) -> str:
    """수신란의 수신자명(기관의 장). 규칙으로 정하지 못하면 '○○의 장'."""
    a = (agency or "").strip()
    if not a:
        return "(수신 기관의 장)"
    for pat, f in _HEAD_RULES:
        if re.search(pat, a):
            return f(a)
    return f"{a}의 장"


def dept_head(dept: str) -> str:
    """수신란 괄호 안의 처리 보조기관: 담당 부서장. 분명하지 않으면 '○○업무담당과장'(규칙 제4조제2항제2호나목)."""
    d = (dept or "").strip()
    if re.search(r"(과|팀|실|국|부|센터|단|소|본부)$", d):
        return d + "장"
    return "계약업무담당과장"


# 지방중소벤처기업청: 발주기관 소재지 관할(공공구매제도 운영요령 제14조의2제2항·제37조의2제1항).
# 공공구매제도 위반 시정요구 사무는 성장지원과(1급지 청), 성장지원과가 없는 2급지 청은 지역정책과
# (중소벤처기업부와 그 소속기관 직제 시행규칙 제13조제3항·제4항제15호, 별표 1). 2026-12-04 law.go.kr 현행본 확인.
# 제주 소재 기관은 어느 청 관할에도 없다 — 중기부 판로정책과에 확인한다.
_SME_REGIONS = [  # (기관명 앞 지역명, 청 이름, 1급지)
    (r"서울", "서울", True), (r"부산", "부산", True), (r"대구|경상북도|경북", "대구경북", True),
    (r"광주|전라남도|전남", "광주전남", True), (r"경기", "경기", True), (r"인천", "인천", False),
    (r"대전|세종", "대전세종", False), (r"울산", "울산", False), (r"강원", "강원", False),
    (r"충청북도|충북", "충북", False), (r"충청남도|충남", "충남", False), (r"전라북도|전북", "전북", False),
    (r"경상남도|경남", "경남", False),
]
_SME_CITIES = [  # 지사·사무소 이름에 흔한 시(소재 도로 연결)
    (r"수원|성남|분당|고양|용인|부천|안산|안양|화성|평택|의정부|파주|김포|시흥|광명|남양주|하남|이천", "경기", True),
    (r"춘천|원주|강릉|속초|동해|삼척", "강원", False), (r"청주|충주|제천", "충북", False),
    (r"천안|아산|논산|공주|보령|서산|당진", "충남", False), (r"전주|군산|익산|정읍|남원|김제|새만금", "전북", False),
    (r"목포|여수|순천|나주|광양", "광주전남", True), (r"포항|경주|구미|안동|김천|영주|상주", "대구경북", True),
    (r"창원|진주|김해|양산|통영|거제|사천", "경남", False),
]
_REGION_TAIL = r"(?:특별시|광역시|특별자치시|특별자치도|통합특별시|도|교육청|\s|$)"


def sme_office(agency: str) -> tuple[str, str] | None:
    """(수신자명, 처리 과장) 또는 None(소재지를 이름으로 정할 수 없음). 기관명이 시·도 이름으로 시작할 때만 정한다
    — '충남대학교'(대전 소재)처럼 지역명이 학교·법인 이름의 일부인 경우는 추정하지 않는다."""
    a = re.sub(r"^\s+", "", agency or "")
    if re.match(r"제주" + _REGION_TAIL, a):
        return None
    if re.match(r"전남광주통합특별시", a):
        return "광주전남지방중소벤처기업청장", "성장지원과장"
    for pat, office, first in _SME_REGIONS:
        if re.match(rf"(?:{pat}){_REGION_TAIL}", a):
            return f"{office}지방중소벤처기업청장", "성장지원과장" if first else "지역정책과장"
    # 공공기관 지사·본부: '한국농어촌공사 충남지역본부 논산지사'처럼 지역명(시·도 또는 주요 시)이 본부·지사 표지와 붙은 경우.
    # 낱말마다 걸리는 지역을 보고, 가장 뒤(가장 하위 조직) 낱말이 한 지역만 가리키면 그 지역으로 본다. '부산울산경남'처럼
    # 한 낱말에 여러 지역이 걸리면 추정하지 않는다.
    tail = r"(?=(?:지역|지방)?(?:본부|지사|지원|지청|사무소|센터|지부|사업단|분원|관리청|국토관리|공항|박물관|도시)|\s|$)"
    for word in reversed(a.split()):
        hits = {(office, first) for pat, office, first in _SME_REGIONS + _SME_CITIES
                if re.search(rf"(?<![가-힣])(?:{pat}){tail}", word)}
        if len(hits) == 1:
            office, first = hits.pop()
            return f"{office}지방중소벤처기업청장", "성장지원과장" if first else "지역정책과장"
        if len(hits) > 1:
            return None
    return None


def _recipient(to: str, agency: str, ci: dict, opts: dict) -> str:
    if to == "pps":  # 수요기관 불법부당 신고센터 — 자체조달 불법사항(구매협력과), 우편·방문 접수처와 같음
        return "조달청장(구매협력과장)"
    if to == "sme":
        hit = sme_office(agency)
        return f"{hit[0]}({hit[1]})" if hit else "관할 지방중소벤처기업청장(공공구매업무담당과장)"
    dept = opts["letter"]["recipient_dept"]
    if not dept:
        same = not ci.get("inst") or ci.get("inst") == agency
        dept = dept_head(ci.get("dept", "") if same else "")
    return f"{agency_head(agency)}({dept})"


def _contact_item(label: str, d: dict) -> str:
    who = " ".join(x for x in (d.get("inst"), d.get("dept"), d.get("name")) if x)
    extra = ", ".join(x for x in (f"전화 {d['tel']}" if d.get("tel") else "", d.get("email") or "") if x)
    return f"{label}: {who}" + (f"({extra})" if extra and who else "")


def _contact_items(ci: dict) -> list[str]:
    """대상 공고 항목에 넣을 수요기관·공고 담당(옛 '참조' 줄)."""
    out = []
    if any(ci.get(k) for k in ("dept", "name", "tel", "email")):
        out.append(_contact_item("수요기관 담당", ci))
    pb = ci.get("pbanc") or {}
    if any(pb.get(k) for k in ("dept", "name", "tel")) and (pb.get("inst") != ci.get("inst") or not out):
        out.append(_contact_item("공고 담당", pb))
    return out


def _items(level: int, texts: list[str]) -> list[str]:
    """같은 수준의 항목 목록. 하나뿐이면 기호 없이(편람 '항목의 구분' 라), 들여쓰기는 수준마다 2타."""
    sym = {0: lambda i: f"{i + 1}.", 1: lambda i: f"{_ITEM[i]}.", 2: lambda i: f"{i + 1})", 3: lambda i: f"{_ITEM[i]})"}[level]
    pad = "  " * level
    if len(texts) == 1:
        return [pad + texts[0]]
    return [f"{pad}{sym(i)} {t}" for i, t in enumerate(texts)]


def _attach_name(src: str) -> str:
    return (src or "").replace("/", "_")


def build(nid: str, v: dict, to: str = "agency", cfg: _config.Config | None = None, *,
          contact_info: dict | None = None, docno: str = "", local: bool | None = None,
          today: date | None = None, n_attach: int | None = None) -> str:
    """공문 텍스트(검토 메모 없음). 붙임은 인용한 파일(cited_sources) 중 앞의 n_attach 건."""
    names = [_attach_name(s) for s in cited_sources(v)]
    if n_attach is not None:
        names = names[:max(n_attach, 0)]
    return _compose(nid, v, to, cfg, contact_info=contact_info, docno=docno, local=local, today=today, attach=names)


def _compose(nid: str, v: dict, to: str, cfg: _config.Config | None, *, contact_info: dict | None, docno: str,
             local: bool | None, today: date | None, attach: list[str]) -> str:
    cfg = cfg or _config.Config()
    opts = letter_options(cfg)
    so, lo = opts["sender"], opts["letter"]
    m = v["meta"]
    grade = v["grade"]
    if grade not in TYPE_BY_GRADE:
        raise ValueError(f"{nid}: 등급 '{grade}' 은 공문 대상이 아닙니다.")
    vtype, law_keys = TYPE_BY_GRADE[grade]
    if _direct_quote(v) and grade != "M":
        vtype, law_keys = "직접생산 확인 요구와 특정 상표·모델 규격의 충돌", ["direct", "brand"]
    agency = m.get("dminsttNm") or m.get("ntceInsttNm") or "(수요기관)"
    if local is None:
        local = regime(m)[0]
    if local:
        law_keys = ["brand_local" if k == "brand" else k for k in law_keys]
    quotes = _quotes(v)
    comp = v.get("competition_items") or []
    t = today or date.today()
    s = cfg.sender
    ci = contact_info or {}

    # ---- 두문: 행정기관명(발신 단체명) · 수신 · (경유), 이어서 본문의 제목
    L = []
    if lo["slogan"]:
        L.append(lo["slogan"])
    L.append(s.org or "(발신 기관명)")
    L.append("")
    L.append(f"수신  {_recipient(to, agency, ci, opts)}")
    L.append("(경유)")
    if to == "pps":
        L.append(f"제목  수요기관 자체조달 불법사항 신고({agency} — {m.get('bidNtceNm', '')})")
    elif to == "sme":
        L.append(f"제목  공공기관 입찰공고의 중소기업제품 구매 관련 법령 위반 의심 사항 신고({agency})")
    else:
        L.append(f"제목  입찰공고 직접생산 관련 확인 및 시정 요청({m.get('bidNtceNm', '')})")
    L.append(RULE)

    # ---- 본문: 1. 취지 2. 대상 공고 3. 확인된 사항 4. 관계 법령 5. 요청 사항
    if to == "pps":
        intro = ("아래 수요기관의 입찰공고에서 관계 법령에 맞지 않는 것으로 보이는 사항을 확인하여 신고하오니, "
                 "「전자조달의 이용 및 촉진에 관한 법률」 제13조제2항에 따라 해당 수요기관에 수정 또는 변경을 요청하여 주시기 바랍니다.")
    elif to == "sme":
        intro = ("아래 입찰공고에서 관계 법령에 맞지 않는 것으로 보이는 사항을 확인하여 신고하오니, "
                 "「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제21조에 따라 해당 공공기관에 대한 "
                 "개선 권고 등 필요한 조치를 하여 주시기 바랍니다.")
    else:
        intro = "귀 기관의 아래 입찰공고에서 관계 법령에 맞지 않는 것으로 보이는 사항을 확인하여 시정을 요청합니다."
    L.append(f"1. {intro}")

    no, order = nid.rsplit("-", 1)
    target = [f"공고번호: {no}(차수 {order})", f"공고명: {m.get('bidNtceNm', '')}", f"수요기관: {agency}"]
    if m.get("bidNtceDt"):
        target.append(f"게시일시: {fmt_dt(m.get('bidNtceDt'))}")
    if comp:
        target.append(f"중소기업자간 경쟁제품 해당 품목: {', '.join(comp)}")
    target += _contact_items(ci)
    L.append("2. 대상 공고")
    L += _items(1, target)

    found: list[tuple[str, list[str]]] = []  # (항목 문장, 하위 인용)
    dq = _direct_quote(v)
    if dq:
        found.append(("이 공고는 입찰 참가자격으로 직접생산 확인을 요구하고 있습니다.",
                      [f"[{dq[0]}] \"…{dq[1][:200]}…\"{source_note(dq[0])}"]))
    elif grade == "A" and v.get("mfg_only"):
        found.append(("이 공고는 입찰 참가자격을 제조물품 등록 업체로 제한하고 있습니다.", []))
    if grade == "M":
        found.append(("구매 품목이 중소기업자간 경쟁제품으로 지정되어 있으나, 공고문과 첨부 문서에서 "
                      "중소기업자간 경쟁입찰 적용이나 직접생산 확인 요구를 확인할 수 없습니다.", []))
    if quotes and grade != "M":
        lead = "그런데 첨부" if found else "이 공고의 첨부"
        found.append((f"{lead} 문서에 특정 제조사의 상표·모델이 다음과 같이 적혀 있습니다.",
                      [f"[{h['source']}] ({hit_tag(h)}) \"…{h['snippet'][:230]}…\"{source_note(h['source'])}"
                       for h in quotes]))
    L.append("3. 확인된 사항")
    one = len(found) == 1
    for i, (head, subs) in enumerate(found):
        L.append(f"  {head}" if one else f"  {_ITEM[i]}. {head}")
        lv = 2  # 인용은 그 항목의 하위 항목 1) 2) (하나뿐이면 기호 없이)
        L += _items(lv, subs) if subs else []

    L.append("4. 관계 법령")
    L += _items(1, [f"{LAW[k][0]}: {LAW[k][1]}" for k in (law_keys + ["pps"] if to == "pps" else law_keys)])

    L.append("5. 요청 사항")
    if to == "pps":
        req = ["해당 수요기관에 대한 사실 확인과 입찰공고 수정·변경 요청(입찰 마감 전 처리 요망)",
               "처리 결과 통지(신고인 연락처는 아래 결문 참조)"]
    elif to == "sme":
        req = ["해당 공공기관에 대한 사실 확인 및 개선 권고", "처리 결과 회신"]
    elif grade == "M":
        req = ["중소기업자간 경쟁입찰 및 직접생산 확인을 적용하여 정정공고하거나, 예외 사유에 해당하는 경우 그 근거를 회신하여 주시기 바랍니다."]
    else:
        req = ["특정 상표·모델 지정을 삭제하고 성능·규격 기준으로 정정공고하여 주시기 바랍니다.",
               "특정 제품이 반드시 필요한 사유가 있는 경우 그 근거를 회신하여 주시기 바랍니다."]
    if to not in ("sme", "pps"):
        dl = fmt_date(t + timedelta(days=int(cfg.letter.reply_days))) if cfg.letter.reply_days else "(    .   .   .)"
        req.append(f"회신 기한: {dl}")
    # 민원처리법: 문서(전자문서 포함) 신청은 접수를 거부할 수 없고(제8조·제9조) 결과는 문서로 통지(제27조).
    # 기관이 부여한 전자우편으로 받은 문서도 접수 절차대로 처리(행정업무규정 제18조제6항). 발신자 정보가 분명해야 한다.
    req.append("이 문서는 「민원 처리에 관한 법률」 제8조에 따른 민원으로 접수하여 주시고, 처리 결과는 같은 법 제27조에 따라 "
               "문서로 통지하여 주시기 바랍니다.")
    L += _items(1, req)

    # 붙임(규칙 제4조제4항) — 둘 이상이면 항목 구분, 마지막 줄 뒤 한 글자(2타) 띄우고 "끝."(규칙 제4조제5항)
    if attach:
        if len(attach) == 1:
            L.append(f"붙임  {attach[0]} 사본 1부.")
        else:
            L.append(f"붙임  1. {attach[0]} 사본 1부.")
            L += [f"      {i}. {a} 사본 1부." for i, a in enumerate(attach[1:], start=2)]
    L[-1] += "  끝."
    L.append("")

    # ---- 결문
    sign = s.name or "(발신 명의)"
    L.append(" " * 16 + sign + (f"  [{lo['seal_mark']}]" if lo["seal_mark"] else ""))
    L.append(RULE_THICK)
    if lo["show_signers"]:
        signers = lo["signers"] or [" ".join(x for x in (so["position"] or s.dept, s.person) if x) or "(직위) (성명)"]
        L.append(_COLSEP.join(signers))
    if lo["cooperators"]:
        L.append("협조자  " + _COLSEP.join(lo["cooperators"]))
    L.append(f"시행  {docno or '(문서번호)'}({fmt_date(t)})" + (f"{_COLSEP}접수" if lo["show_receipt"] else ""))
    addr = " ".join(x for x in (so["postcode"], s.address) if x) or "(우편번호) (주소)"
    L.append(f"우 {addr}" + (f" / {so['homepage']}" if so["homepage"] else ""))
    def lab(name, num):  # 전화번호(02)000-0000 — 별지 제1호서식 '전화번호(   )'
        n = fmt_tel(num)
        return f"{name}{n}" if n.startswith("(") else f"{name} {n}"

    tel = " ".join(x for x in (lab("전화번호", s.phone) if s.phone else "", lab("팩스번호", s.fax) if s.fax else "") if x)
    tail = [x for x in (tel, s.email, lo["disclosure"]) if x]
    if not (s.phone or s.email):
        tail.insert(0, "(연락처)")
    L.append(" / ".join(tail))
    L.append(RULE)
    return "\n".join(L)


# ---------------------------------------------------------------- 검토 메모

OBJECTION_MIN = 50_000_000  # 물품·용역 이의신청 기준금액(국가·지방계약법 시행령 제110조)


def objection(v: dict, local: bool) -> dict:
    """계약법 이의신청 대상·기한(게시일을 '안 날'로 보아 계산). 반환 {"ok", "basis", "know_days", "act_days", "by", "why"}"""
    m = v.get("meta") or {}
    try:
        price = float(m.get("presmptPrce") or v.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    kind = str((v.get("institution") or {}).get("kind") or "")
    if re.search(r"공기업|준정부", kind):
        basis, know, act = "공기업·준정부기관 계약사무규칙 제17조", 15, 20
    elif re.search(r"지방공사|지방공단|지방공기업|도시공사|시설관리공단", kind + " " + str(m.get("dminsttNm") or "")):
        basis, know, act = "지방공기업법 제64조의6(지방계약법 제34조 준용)", 15, 20
    elif local:
        basis, know, act = "지방계약법 제34조", 15, 20
    else:
        basis, know, act = "국가계약법 제28조", 25, 30
    posted = None
    dt = str(m.get("bidNtceDt") or "")
    if re.match(r"\d{8}", dt):
        posted = datetime.strptime(dt[:8], "%Y%m%d")
    by = (posted + timedelta(days=know - 1)) if posted else None
    ok = price >= OBJECTION_MIN
    why = (f"추정가격 {price:,.0f}원 ≥ 5천만 원" if ok else
           f"추정가격 {price:,.0f}원 < 5천만 원 — 이의신청 대상 아님" if price else "추정가격 미상 — 대상 여부 확인")
    return {"ok": ok, "basis": basis, "know_days": know, "act_days": act, "by": by.strftime("%Y-%m-%d") if by else "", "why": why}


def filing_guide(v: dict, local: bool) -> list[str]:
    """검토 메모의 송부 경로 안내(공식 접수·이메일·이의신청·무응답 시)."""
    m = v.get("meta") or {}
    ob = objection(v, local)
    L = [f"- [ ] **공식 접수: 문서24**(https://docu.gdoc.go.kr, 법인·단체 명의, 무료) — 수신기관 '{m.get('dminsttNm', '')}' 검색, "
         "공문 DOCX 첨부, 직인 날인 권장. 보낸 뒤 '접수' 상태를 확인하고 `cases sent <ID> --via 문서24`"
         " (이미 이메일로 보냈으면 `cases filed <ID> --via 문서24 --ref 접수번호`). 약관상 자동 발송은 할 수 없다.",
         "- 이메일: 기관이 부여한 담당자 주소로 보내면 접수 대상이지만(행정업무규정 제18조제6항) 접수 여부를 밖에서 확인할 수 없다 — 보조 수단.",
         f"- 이의신청({ob['basis']}): {ob['why']}. 안 날부터 {ob['know_days']}일·있은 날부터 {ob['act_days']}일"
         + (f" — 게시일 기준 {ob['by']}까지" if ob["by"] else "")
         + ". 신청인은 불이익을 받은 자(입찰 참가 예정 회원사) 명의, 제출 방법은 공고문의 '이의신청 방법'을 따른다.",
         "- 무응답(고충민원 7일·건의민원 14일, 토·공휴일 제외)이면: 재요청 → 국민신문고 고충민원·소극행정 신고"
         + (" → 지방중기청 신고(`letter <ID> --to sme`)" if v.get("grade") == "M" else "") + "."]
    return L


def review_memo(nid: str, v: dict, *, local: bool, basis: str, contact_info: dict, cfg: _config.Config,
                attachments: list[dict], letters: list[str], deadline: str = "", recipient: dict | None = None) -> str:
    grade = v["grade"]
    vtype = TYPE_BY_GRADE.get(grade, ("", []))[0]
    quotes = _quotes(v)
    m = v.get("meta") or {}
    L = [f"# 검토 메모 — {nid}", "", "이 파일은 공문에 넣지 않는다. 송부 전 사람이 확인한다. 자동 발송(send.enabled=true)이면 보류 사유가 없는 건은 사람 확인 없이 나간다 — `python -m g2b send --check` 로 미리 본다.", "",
         f"- 등급: {grade} ({vtype})", f"- 공고명: {m.get('bidNtceNm', '')}", f"- 수요기관: {m.get('dminsttNm', '')} / 공고기관: {m.get('ntceInsttNm', '')}"]
    if deadline:
        L.append(f"- 입찰 마감: {deadline}")
    try:  # 판정 기준(g2b/policy.toml): 적용된 기준과 기준별로 보내기 전에 확인할 것
        from . import policy as _policy

        pres = _policy.evaluate(v)
        L += ["", "## 적용된 판정 기준(docs/판정기준.md)", ""] + _policy.memo_lines(pres)
        chk = _policy.check_lines(pres)
    except Exception as e:  # noqa: BLE001 — 정책 파일 오류가 초안 작성을 막지 않게
        L += ["", "## 적용된 판정 기준(docs/판정기준.md)", "", f"- 계산 실패: {type(e).__name__}: {e}"]
        chk = []
    L += ["", "## 보내기 전에 볼 것", ""] + (chk or ["- 판정 기준에 따른 추가 확인 없음 — 아래 '확인할 것'만 본다."])
    L += ["", "## 확인할 것", ""]
    try:
        from .cases import parse_dt

        dl = parse_dt(deadline)
        if dl and dl < datetime.now():
            L.append(f"- [ ] **입찰 마감({deadline})이 이미 지났다.** 시정 요청보다 지방중기청 신고(--to sme)나 다음 공고 대비가 맞는지 판단한다.")
    except ImportError:
        pass
    if grade == "B":
        L.append("- [ ] '동등 이상' 허용 문구가 있어 위반으로 단정하기 어렵다. 공문보다 질의·의견 제출이 적절할 수 있다.")
    if any(h.get("compat") for h in quotes):
        L.append("- [ ] 기존 설비 호환·연동 문맥이 있다. 정당한 사유일 수 있으니 원문을 확인한다.")
    if grade == "M":
        L.append("- [ ] 시행령 제7조제1항의 예외(우선구매·유찰 후 재입찰·특별한 사정 등)에 해당하는지, 스캔본 문서에 요구 문구가 있는지 확인한다.")
    L += [
        "- [ ] 인용문이 원문 파일과 일치하는지(attachments/ 의 사본과 대조), 공고가 이미 정정·취소되지 않았는지",
        f"- [ ] 적용 법령: {'지방계약' if local else '국가계약'} 으로 보고 근거 예규를 골랐다(근거: {basis}). 실제 적용 법령을 확인한다."
        + (" 지방 집행기준 인용문은 2026. 7. 1. 시행본 기준이며, 현행본(2026. 11. 6. 시행)의 항목 번호를 확인해야 한다." if local else ""),
    ]
    opts = letter_options(cfg)
    blanks = [n for n, val in (("발신 기관명(sender.org)", cfg.sender.org), ("발신 명의", cfg.sender.name),
                               ("담당자", cfg.sender.person), ("연락처", cfg.sender.phone or cfg.sender.email),
                               ("우편번호·주소", opts["sender"]["postcode"] and cfg.sender.address),
                               ("공개 구분", opts["letter"]["disclosure"]), ("회신 기한", cfg.letter.reply_days),
                               ("문서번호 규칙", cfg.letter.docno_format)) if not val]
    if blanks:
        L.append(f"- [ ] config.toml 에 없어 빈칸으로 둔 항목: {', '.join(blanks)}")
    agency = m.get("dminsttNm") or m.get("ntceInsttNm") or ""
    L.append(f"- [ ] 수신란 '{_recipient('agency', agency, contact_info, opts)}' — 기관장 직위와 처리 부서를 기관 누리집에서 확인한다"
             " (기관명에서 규칙으로 만든 것. 고정하려면 [letter] recipient_dept).")
    so = sme_office(agency)
    L.append("- [ ] 지방중기청 신고(--to sme) 수신: "
             + (f"{so[0]}({so[1]}) — 수요기관명의 시·도로 정했다. 실제 소재지가 다르면 고친다."
                if so else "수요기관명으로 소재지를 정하지 못했다. 소재지 관할 지방중기청(1급지 성장지원과, 2급지 지역정책과)을 찾아 적는다"
                           " — 제주 소재면 중기부 판로정책과에 확인.")
             + " 상표 지정 자체는 판로지원법 위반이 아니므로 지방중기청에는 경쟁제품(M) 건을 보내고,"
               " 상표 지정은 수요기관 시정 요청이나 조달청 '수요기관 불법부당 신고센터'로 보낸다.")
    refs = [x.split("  ", 1)[1] for x in contact_lines(contact_info)]
    L.append(f"- [ ] 수신처 담당: {' / '.join(refs) or '(상세 응답에 없음 — 기관 누리집에서 확인)'}")
    if recipient is not None:
        if recipient.get("email"):
            L.append(f"- [ ] 수신 이메일: {recipient['email']} — {recipient.get('why', '')}"
                     + (" (자동 발송 가능 주소)" if recipient.get("auto_ok") else " (자동 발송 불가 — 사람이 확인 후 send --nid)"))
        else:
            L.append(f"- [ ] 수신 이메일 없음 — {recipient.get('why', '')}. 문서24 등으로 수동 송부 후 cases sent --via")
        for c in (recipient.get("candidates") or [])[:5]:
            if c.get("email") != recipient.get("email"):
                L.append(f"  - 후보: {c['email']} ({c['role']}, {c['domain_why']}) — {c['context'][:90]}")
    if any(OUTSIDE.match(s or "") for s in cited_sources(v)):
        L.append("- [ ] 사전규격·발주계획 단계 첨부를 인용했다. 확정 공고 첨부에도 같은 문구가 있는지 확인한다.")
    if v.get("attach_state") and v["attach_state"] != "받음":
        L.append(f"- [ ] 첨부 상태: {v['attach_state']} — 근거가 빠졌을 수 있다.")
    if v.get("parse_errors"):
        L.append(f"- [ ] 읽지 못한 첨부 {len(v['parse_errors'])}건: " + "; ".join(e[:60] for e in v["parse_errors"][:5]))
    if v.get("confidence"):
        L += ["", "## 탐지 신뢰도", "", f"- {v['confidence']} ({float(v.get('confidence_score') or 0):.2f}) — 실제 자동 발송은 high 일 때만"]
        L += [f"- 근거 신호: {x}" for x in (v.get("reasons") or [])]
        L += [f"- 반대 신호: {x}" for x in (v.get("counter_signals") or [])]
    L += ["", "## 송부 경로(2026-12-06 조사 — docs/안내서.md '공문은 어디로 접수하나')", ""] + filing_guide(v, local)
    inst = v.get("institution")
    if inst:
        L += ["", "## 기관 판정", "", f"- 공공기관: {inst.get('public')} / 구분: {inst.get('regime')} / 유형: {inst.get('kind')}", f"- 사유: {inst.get('reason')}"]
    llm = v.get("llm")
    if llm:
        L += ["", "## LLM 2차 판정(참고용 — 등급을 바꾸지 않음)", ""]
        for kk, val in llm.items():
            L.append(f"- {kk}: {json.dumps(val, ensure_ascii=False) if not isinstance(val, str) else val}")
    L += ["", "## 인용 근거", ""]
    dq = _direct_quote(v)
    if dq:
        L.append(f"- 직접생산 요구: [{dq[0]}] {dq[1][:300]}")
    for h in quotes:
        flags = ",".join(f for f in ("mandate", "equiv", "compat") if h.get(f))
        L.append(f"- [{h.get('source')}] {hit_tag(h)} ({flags or '-'}): {h.get('snippet', '')[:300]}")
    L += ["", "## 붙임 사본", ""]
    if not attachments:
        L.append("- (인용 파일 없음)")
    for a in attachments:
        L.append(f"- {a['source']} → {a['saved'] or '찾지 못함'}" + (f" (원본: {a['origin']})" if a.get("origin") else ""))
    L += ["", "## 초안 파일", ""] + [f"- {p}" for p in letters]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- 붙임 사본


def _zip_name(info: zipfile.ZipInfo) -> str:
    try:
        from .extract import _zip_name as zn

        return zn(info)
    except ImportError:
        return info.filename


def _limits():
    """해제 상한 — 탐지(extract)와 같은 수치를 쓴다."""
    from . import extract

    return (getattr(extract, "MAX_ZIP_MEMBER", 200 * 1024 * 1024), getattr(extract, "MAX_TOTAL_UNZIP", 1024 * 1024 * 1024),
            getattr(extract, "MAX_MEMBERS", 5000), getattr(extract, "MAX_DEPTH", 3))


def _wanted(name: str, want: set[str] | None) -> bool:
    return want is None or name in want or Path(name).name in want or Path(name).name in {Path(w).name for w in want}


def _walk_raw(folder: Path, want: set[str] | None = None, skipped: dict | None = None):
    """(표시 이름, 원본 위치 설명, bytes) — ZIP 안(중첩 포함)의 파일까지. 감사 17:
    필요한 파일(want)과 중첩 ZIP 만 읽고, 멤버 크기·해제 총량·멤버 수·중첩 깊이 상한을 지킨다.
    상한 때문에 읽지 않은 파일은 skipped[이름] 에 사유를 남긴다(조용히 생략하지 않음)."""
    max_member, max_total, max_members, max_depth = _limits()
    budget = {"bytes": 0, "members": 0}
    skipped = skipped if skipped is not None else {}

    def take(name: str, size: int) -> bool:
        if size > max_member:
            skipped[name] = f"크기 상한({max_member:,}B) 초과로 읽지 않음"
            return False
        if budget["bytes"] + size > max_total:
            skipped[name] = f"해제 총량 상한({max_total:,}B) 초과로 읽지 않음"
            return False
        budget["bytes"] += size
        return True

    def from_zip(data: bytes, where: str, depth: int):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            return
        with z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                budget["members"] += 1
                name = _zip_name(info)
                if budget["members"] > max_members:
                    skipped.setdefault(name, f"멤버 수 상한({max_members}) 초과로 읽지 않음")
                    return
                nested = name.lower().endswith(".zip")
                if not (_wanted(name, want) or nested):
                    continue  # 필요 없는 멤버는 풀지 않는다
                if nested and depth >= max_depth and not _wanted(name, want):
                    skipped.setdefault(name, f"중첩 깊이 상한({max_depth}) 초과로 읽지 않음")
                    continue
                if not take(name, info.file_size):
                    continue
                b = z.read(info)
                if _wanted(name, want):
                    outside = re.match(r"^(사전규격|발주계획)", where)
                    display = f"{outside.group(1)}/{name}" if outside and not name.startswith(outside.group(1)) else name
                    yield display, f"{where} 안의 {name}", b
                if nested and depth < max_depth:
                    yield from from_zip(b, f"{where} 안의 {name}", depth + 1)

    if not folder.exists():
        return
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        is_zip = zipfile.is_zipfile(p)
        if not (_wanted(p.name, want) or is_zip):
            continue
        b = p.read_bytes()
        if _wanted(p.name, want):
            yield p.name, p.name, b
        if is_zip:
            yield from from_zip(b, p.name, 1)


def _drop_stale_duplicates(att_dir: Path, atts: list[dict]) -> None:
    """이름만 다른 예전 사본(이번에 모은 파일과 내용이 같은 것)을 지운다. 다른 내용의 파일은 건드리지 않는다."""
    import hashlib

    if not att_dir.exists():
        return
    keep = {Path(a["saved"]).name for a in atts if a.get("saved")}
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()  # noqa: E731
    fresh = {digest(att_dir / n) for n in keep if (att_dir / n).is_file()}
    for p in att_dir.iterdir():
        if p.is_file() and p.name not in keep and digest(p) in fresh:
            p.unlink()


def collect_attachments(nid: str, sources: list[str], dest: Path, raw_dir: Path | None = None) -> list[dict]:
    """인용한 파일을 data/raw/<nid>/ 에서 찾아 dest 로 복사(ZIP 안이면 꺼낸다)."""
    raw_dir = raw_dir or (RAW / nid)
    want = {s: None for s in sources}
    rank = {s: 99 for s in sources}
    skipped: dict[str, str] = {}
    for name, origin, data in _walk_raw(raw_dir, set(sources), skipped):
        for s in want:
            if name == s:
                score = 0
            elif Path(name).name == Path(s).name and bool(OUTSIDE.match(name)) == bool(OUTSIDE.match(s)):
                score = 1
            else:
                continue
            if score < rank[s]:
                want[s], rank[s] = (origin, data), score
            elif score == rank[s] and want[s] and want[s][1] != data:
                want[s] = ("", None)
    out = []
    if any(want.values()):
        dest.mkdir(parents=True, exist_ok=True)
    for s, hit in want.items():
        if not hit or hit[1] is None:
            why = skipped.get(s) or skipped.get(Path(s).name) or next((w for n, w in skipped.items() if Path(n).name == Path(s).name), "")
            if hit and hit[1] is None:
                why = "내용이 다른 동명 파일이 여러 개 있어 원본을 특정하지 못함"
            out.append({"source": s, "saved": "", "origin": "", "note": why})
            continue
        origin, data = hit
        fn = s.replace("/", "_") or "file"
        target = dest / fn
        target.write_bytes(data)
        out.append({"source": s, "saved": str(target.relative_to(ROOT) if target.is_relative_to(ROOT) else target),
                    "origin": origin if origin != s else ""})
    return out


# ---------------------------------------------------------------- DOCX

PAGE_MM = (210, 297)                                          # 영 제7조제6항
MARGIN_MM = {"top": 20, "left": 20, "right": 20, "bottom": 10}  # 규칙 별표 4 제2호(서식 용지 여백)
BODY_PT = 11
_SYM = re.compile(r"^(\d+\.|[가-힣]\.|\d+\)|[가-힣]\)|\(\d+\)|\([가-힣]\)|[①-⑳]|[㉮-㉻]|[-□○ㆍ])\s")


def parse_letter(text: str) -> dict:
    """build 가 만든 텍스트를 {head, body, sign, foot} 로 나눈다(DOCX 변환·시험용).

    head: 두문 줄(행정기관명 앞은 홍보문구), body: 본문 줄(제목 아래 가는 선 ~ 발신명의 전),
    sign: 발신명의 줄, foot: 결문 줄(굵은 선 아래 ~ 마지막 가는 선 전).
    """
    lines = text.split("\n")
    try:
        i1 = lines.index(RULE)
        i2 = lines.index(RULE_THICK)
    except ValueError:
        return {"head": [], "body": lines, "sign": "", "foot": []}
    pre = [x for x in lines[i1 + 1:i2]]
    k = max(j for j, x in enumerate(pre) if x.strip()) if any(x.strip() for x in pre) else -1
    foot = lines[i2 + 1:]
    while foot and (not foot[-1].strip() or foot[-1] == RULE):
        foot.pop()
    return {"head": lines[:i1], "body": [x for x in pre[:k] if x.strip()] if k >= 0 else [],
            "sign": pre[k].strip() if k >= 0 else "", "foot": foot}


def _w(s: str) -> int:
    """타수(한글·전각 2, 그 밖 1) — 2타 = 한글 한 글자."""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def write_docx(text: str, path: Path) -> bool:
    """공문 텍스트를 별지 제1호서식 모양의 DOCX로. python-docx 가 없으면 False."""
    return _write_docx(text, path)


def _write_docx(text: str, path: Path, font: str = "맑은 고딕") -> bool:
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Mm, Pt, RGBColor
    except ImportError:
        return False

    P_AFTER = ("w:shd", "w:tabs", "w:suppressAutoHyphens", "w:kinsoku", "w:wordWrap", "w:overflowPunct",
               "w:topLinePunct", "w:autoSpaceDE", "w:autoSpaceDN", "w:bidi", "w:adjustRightInd", "w:snapToGrid",
               "w:spacing", "w:ind", "w:contextualSpacing", "w:mirrorIndents", "w:suppressOverlap", "w:jc",
               "w:textDirection", "w:textAlignment", "w:textboxTightWrap", "w:outlineLvl", "w:divId",
               "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange")
    R_AFTER = ("w:shd", "w:fitText", "w:vertAlign", "w:rtl", "w:cs", "w:em", "w:lang", "w:eastAsianLayout",
               "w:specVanish", "w:oMath")

    def border(p, side: str, sz: int, color: str = "000000"):
        pPr = p._p.get_or_add_pPr()
        b = pPr.find(qn("w:pBdr"))
        if b is None:
            b = OxmlElement("w:pBdr")
            pPr.insert_element_before(b, *P_AFTER)
        e = OxmlElement(f"w:{side}")
        for k, val in (("val", "single"), ("sz", str(sz)), ("space", "4"), ("color", color)):
            e.set(qn(f"w:{k}"), val)
        b.append(e)

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(PAGE_MM[0]), Mm(PAGE_MM[1])
    sec.top_margin, sec.left_margin = Mm(MARGIN_MM["top"]), Mm(MARGIN_MM["left"])
    sec.right_margin, sec.bottom_margin = Mm(MARGIN_MM["right"]), Mm(MARGIN_MM["bottom"])
    sec.header_distance, sec.footer_distance = Mm(8), Mm(4)
    width = Mm(PAGE_MM[0] - MARGIN_MM["left"] - MARGIN_MM["right"])

    st = doc.styles["Normal"]
    st.font.name = font
    st.font.size = Pt(BODY_PT)
    rpr = st.element.get_or_add_rPr()
    rf = rpr.get_or_add_rFonts()
    for k in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rf.set(qn(k), font)
    lang = OxmlElement("w:lang")
    lang.set(qn("w:val"), "ko-KR")
    lang.set(qn("w:eastAsia"), "ko-KR")
    rpr.append(lang)
    pf = st.paragraph_format
    pf.space_before, pf.space_after, pf.line_spacing = Pt(0), Pt(0), 1.3
    unit = Pt(BODY_PT).emu / 2  # 1타

    def para(txt="", *, align=None, bold=False, size=None, left=0.0, first=0.0, before=0, after=0, keep=False):
        p = doc.add_paragraph()
        f = p.paragraph_format
        if align is not None:
            p.alignment = align
        f.space_before, f.space_after = Pt(before), Pt(after)
        if left or first:
            f.left_indent, f.first_line_indent = int(left), int(first)
        if keep:
            f.keep_with_next = True
        if txt:
            r = p.add_run(txt)
            r.bold = bold or None
            if size:
                r.font.size = Pt(size)
        return p

    def cols(p, n: int):
        for i in range(1, n):
            p.paragraph_format.tab_stops.add_tab_stop(int(width * i / n), WD_TAB_ALIGNMENT.LEFT)

    parts = parse_letter(text)
    if not parts["head"]:  # 구분선이 없는 옛 형식: 줄 그대로
        for line in text.split("\n"):
            para(line.strip(), left=unit * (len(line) - len(line.lstrip(" "))))
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
        return True

    # 두문: (홍보문구) 행정기관명 — 가운데·굵게, 그 아래 수신·(경유)·제목, 제목 밑 가는 선
    head = parts["head"]
    ri = next((i for i, x in enumerate(head) if x.startswith("수신")), len(head))
    org_i = max((i for i, x in enumerate(head[:ri]) if x.strip()), default=-1)
    for i, x in enumerate(head):
        if i < org_i and x.strip():
            para(x.strip(), align=WD_ALIGN_PARAGRAPH.CENTER, size=9)
        elif i == org_i:
            para(x.strip(), align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size=18, after=14)
        elif x.strip():
            m = re.match(r"^(수신|제목)(\s+)(.*)$", x)
            if m:
                lab = m.group(1) + "  "
                p = para(after=2 if m.group(1) != "제목" else 6, left=unit * _w(lab), first=-unit * _w(lab))
                p.add_run(lab)
                p.add_run(m.group(3)).bold = True if m.group(1) == "제목" else None
                if m.group(1) == "제목":
                    border(p, "bottom", 6)
            else:
                para(x.strip(), after=2)

    # 본문: 항목 기호에 맞춘 내어쓰기(수준마다 2타), "붙임"은 붙임 다음 첫 글자 위치에 맞춤
    for k, line in enumerate(parts["body"]):
        n = len(line) - len(line.lstrip(" "))
        s = line.strip()
        before = 6 if k == 0 else (4 if n == 0 and not s.startswith("붙임") else 0)
        if s.startswith("붙임"):
            rest = s[2:].lstrip()
            mm = _SYM.match(rest)
            lead = _w("붙임  ") + (_w(mm.group(0)) if mm else 0)
            para("붙임  " + rest, left=unit * lead, first=-unit * lead, before=6)
            continue
        mm = _SYM.match(s)
        sym = _w(mm.group(0)) if mm else 0
        para(s, left=unit * (n + sym), first=-unit * sym, before=before)

    # 결문: 발신명의(가운데·굵게, 직인생략 등은 오른쪽 상자), 굵은 회색 선, 결재·시행·주소·연락처, 끝 가는 선
    sign = parts["sign"]
    seal = ""
    ms = re.match(r"^(.*?)\s+\[(.+)\]$", sign)
    if ms:
        sign, seal = ms.group(1), ms.group(2)
    p = para(align=WD_ALIGN_PARAGRAPH.CENTER, before=30, after=18, keep=True)
    r = p.add_run(sign)
    r.bold, r.font.size = True, Pt(16)
    if seal:
        p.add_run("   ")
        r2 = p.add_run(seal)
        r2.font.size = Pt(9)
        b = OxmlElement("w:bdr")
        for kk, val in (("val", "single"), ("sz", "6"), ("space", "2"), ("color", "000000")):
            b.set(qn(f"w:{kk}"), val)
        r2._r.get_or_add_rPr().insert_element_before(b, *R_AFTER)
    bar = para(keep=True)  # 굵은 회색 선(빈 문단의 아래 테두리 — 위 테두리는 일부 뷰어가 그리지 않는다)
    bar.paragraph_format.line_spacing = Pt(4)
    border(bar, "bottom", 24, "A6A6A6")
    foot = parts["foot"]
    for k, line in enumerate(foot):
        cells = re.split(r"\s{4,}", line.strip())
        p = para("\t".join(cells), after=2, before=4 if k == 0 else 0, keep=k < len(foot) - 1)
        for run in p.runs:
            run.font.size = Pt(BODY_PT - 1)
        if len(cells) > 1:
            cols(p, len(cells))
        if k == len(foot) - 1:
            border(p, "bottom", 6)

    # 쪽 번호: 문서 중앙 하단(규칙 제18조제1호)
    fp = sec.footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    rr = OxmlElement("w:r")
    tt = OxmlElement("w:t")
    tt.text = "1"
    rr.append(tt)
    fld.append(rr)
    fp._p.append(fld)
    for run in fp.runs:
        run.font.color.rgb = RGBColor(0x59, 0x59, 0x59)

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return True


# ---------------------------------------------------------------- 묶어서 저장


def write_letters(nid: str, v: dict, targets=("agency",), cfg: _config.Config | None = None, *,
                  docno: str = "", out_root: Path | None = None, today: date | None = None) -> dict:
    """공문(md, docx) + review.md + attachments/ 를 data/letters/<nid>/ 에 쓴다. 경로 dict 반환."""
    from . import scope

    scope.require(v)
    cfg = cfg if cfg is not None else _config.load()
    if v.get("grade") not in TYPE_BY_GRADE:
        raise ValueError(f"{nid}: 등급 '{v.get('grade')}' 은 공문 대상이 아닙니다.")
    import hashlib
    import os
    import shutil

    from . import cli, evidence

    fingerprint = draft_fingerprint(v, cfg)
    docs = cli._docs_from_cache(nid, title=(v.get("meta") or {}).get("bidNtceNm") or "")
    v = evidence.validate_ai(v, docs)
    if v.get("grade") != "M" and not _quotes(v):
        raise ValueError(f"{nid}: 공문에 넣을 원문 근거가 없습니다. 첨부를 다시 읽고 판정하세요.")

    folder = (out_root or OUT) / nid
    folder.parent.mkdir(parents=True, exist_ok=True)
    # 새 초안은 임시 폴더에 다 만든 뒤 한꺼번에 바꿔 넣는다 — 도중에 실패하면 이전 초안이 그대로 남고(감사 15),
    # 이번에 인용하지 않은 옛 첨부 사본은 사라진다(감사 23). manifest.json 이 현재 첨부 목록과 초안 해시를 적는다.
    tmp = folder.parent / f".{nid}.tmp-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    try:
        detail = load_detail(nid)
        notice = load_notice(nid)
        meta = {**notice, **{k: val for k, val in (v.get("meta") or {}).items() if val}}
        local, basis = regime(meta, detail)
        ci = contact(nid, notice, detail)
        atts = collect_attachments(nid, cited_sources(v), tmp / "attachments")
        for a in atts:  # 기록용 경로는 최종 위치로
            if a.get("saved"):
                fin = folder / "attachments" / Path(a["saved"]).name
                a["saved"] = str(fin.relative_to(ROOT) if fin.is_relative_to(ROOT) else fin)
        paths = {"dir": str(folder), "letters": [], "docx": [], "attachments": atts}
        names = [_attach_name(a["source"]) for a in atts if a["saved"]]
        font = letter_options(cfg)["letter"]["font"] or "맑은 고딕"
        produced = []
        for to in targets:
            body = _compose(nid, v, to, cfg, contact_info=ci, docno=docno, local=local, today=today, attach=names)
            (tmp / f"letter_{to}.md").write_text(body + "\n")
            produced.append(f"letter_{to}.md")
            paths["letters"].append(str(folder / f"letter_{to}.md"))
            if _write_docx(body, tmp / f"letter_{to}.docx", font=font):
                produced.append(f"letter_{to}.docx")
                paths["docx"].append(str(folder / f"letter_{to}.docx"))
            if to == "pps":
                (tmp / "report_pps.txt").write_text(pps_form(nid, v, cfg, body))
                produced.append("report_pps.txt")
        from .cases import detail_deadline

        deadline = clean_html(detail_deadline(detail))
        try:
            from . import recipients

            rinfo = recipients.resolve(nid, v, cfg, contact=ci, notice=notice)
        except Exception as e:  # noqa: BLE001 — 주소 결정 오류가 초안 생성을 막지 않게
            rinfo = {"email": "", "why": f"주소 결정 오류: {e}", "candidates": []}
        paths["recipient"] = rinfo
        memo = review_memo(nid, v, local=local, basis=basis, contact_info=ci, cfg=cfg, attachments=atts,
                           letters=[Path(p).name for p in paths["letters"] + paths["docx"]], deadline=deadline,
                           recipient=rinfo)
        (tmp / "review.md").write_text(memo)
        produced.append("review.md")
        # 승인 당시 대조 기준을 초안과 함께 보존한다. 재수집으로 원문 캐시가 바뀌어도 기준은 유지된다.
        snapshot = {"version": evidence.VERSION, "nid": nid, "evidence_hash": v.get("evidence_hash"),
                    "quotes": _quotes(v), "keys": evidence.keys(v), "scope": scope.assess(v)}
        (tmp / "evidence.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=2))
        (tmp / "baseline.txt").write_text("\n\n".join(f"[{name}]\n{text}" for name, text in docs if name != "공고명"))
        produced += ["evidence.json", "baseline.txt"]
        att_tmp = tmp / "attachments"
        manifest = {"nid": nid, "grade": v.get("grade"), "draft_fingerprint": fingerprint,
                    "scope": scope.assess(v),
                    "evidence_hash": v.get("evidence_hash"), "evidence_keys": evidence.keys(v),
                    "reply_due": ((today or date.today()) + timedelta(days=cfg.letter.reply_days)).isoformat() if cfg.letter.reply_days else "",
                    "letters": [x for x in produced if x.startswith("letter_")],
                    "attachments": sorted(p.name for p in att_tmp.iterdir() if p.is_file()) if att_tmp.is_dir() else [],
                    "letter_sha": {x: hashlib.sha256((tmp / x).read_bytes()).hexdigest() for x in produced if x.endswith(".md")}}
        (tmp / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
        produced.append("manifest.json")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    # 바꿔 넣기
    folder.mkdir(parents=True, exist_ok=True)
    for name in produced:
        os.replace(tmp / name, folder / name)
    if (folder / "attachments").exists():
        shutil.rmtree(folder / "attachments")
    if (tmp / "attachments").exists():
        os.replace(tmp / "attachments", folder / "attachments")
    shutil.rmtree(tmp, ignore_errors=True)
    paths["review"] = str(folder / "review.md")
    return paths


def main():
    ap = argparse.ArgumentParser(prog="g2b letter", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("nid")
    ap.add_argument("--to", choices=["agency", "sme", "pps", "both", "all"], default="all",
                    help="all: 설정 경로(route)대로 / both: 기관+지방중기청 / pps: 조달청 신고서")
    ap.add_argument("--findings", default=str(DATA / "findings_g2b.json"))
    ap.add_argument("--config", default=None, help="config.toml 경로(기본: 저장소 루트)")
    a = ap.parse_args()
    f = json.loads(Path(a.findings).read_text())
    if a.nid not in f:
        raise SystemExit(f"{a.nid}: 탐지 결과에 없습니다.")
    if f[a.nid].get("grade") not in G.LETTER:
        raise SystemExit(f"{a.nid}: 등급 '{f[a.nid].get('grade')}' 은 공문 대상이 아닙니다.")
    docno = ""
    try:
        from . import cases

        docno = cases.get_docno(a.nid) or ""
    except Exception:  # noqa: BLE001 — 사건 대장이 없어도 초안은 만든다
        pass
    cfg = _config.load(a.config)
    targets = (targets_for(f[a.nid].get("grade"), cfg) if a.to == "all" else ("agency", "sme") if a.to == "both" else (a.to,))
    p = write_letters(a.nid, f[a.nid], targets, cfg, docno=docno)
    for x in p["letters"] + p["docx"] + [p["review"]]:
        print(x)
    for at in p["attachments"]:
        print(f"  붙임: {at['source']} → {at['saved'] or '찾지 못함'}")


if __name__ == "__main__":
    main()
