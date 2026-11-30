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
from datetime import date, datetime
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
    "compete": (
        "「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제7조제1항",
        "공공기관의 장은 경쟁제품에 대하여는 대통령령으로 정하는 특별한 사유가 없으면 중소기업자만을 대상으로 하는 제한경쟁 또는 "
        "중소기업자 중에서 지명경쟁 입찰에 따라 조달계약을 체결하여야 합니다.",
    ),
}

TYPE_BY_GRADE = {
    "A": ("직접생산(제조) 제한 공고의 특정 상표·모델 지정", ["brand", "direct"]),
    "T": ("특정 상표·모델 지정", ["brand"]),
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
    return f"{h.get('brand', '')}" + (f" {models}" if models else "")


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
    """공문에 인용할 근거: 강제 표현 > 모델 지정 > 기타 순, 파일·모델 중복 제거."""
    hits = sorted(
        v.get("hits") or [],
        key=lambda h: (not h.get("mandate"), not h.get("models"), h.get("equiv", False)),
    )
    strong = [h for h in hits if h.get("models") or h.get("mandate")]
    hits = strong or hits  # 모델·강제 표현이 있는 근거가 있으면 그것만 인용
    out, seen = [], set()
    for h in hits:
        key = (h.get("source"), h.get("brand"), tuple(h.get("models") or []))
        if key in seen:
            continue
        seen.add(key)
        out.append(h)
        if len(out) >= limit:
            break
    return out


_DP = re.compile(r"^\[(.+?\.(?:hwpx?|pdf|xlsx?|docx?|txt|zip|pptx?|hml))\] (.*)$", re.S | re.I)


def _direct_quote(v: dict) -> tuple[str, str] | None:
    if not v.get("direct_prod"):
        return None
    mm = _DP.match(v["direct_prod"][0])
    return (mm.group(1), mm.group(2)) if mm else ("공고문", v["direct_prod"][0])


def cited_sources(v: dict) -> list[str]:
    """공문에 인용한 파일 이름(중복 제거, 순서 유지)."""
    out = []
    dq = _direct_quote(v)
    if dq and v.get("grade") in ("A", "B"):
        out.append(dq[0])
    out += [h.get("source", "") for h in _quotes(v)] if v.get("grade") != "M" else []
    return [s for i, s in enumerate(out) if s and s not in out[:i] and s not in ("공고명", "공고문")]


# ---------------------------------------------------------------- 공문 본문

_ITEM = "가나다라마바사아자차"


def build(nid: str, v: dict, to: str = "agency", cfg: _config.Config | None = None, *,
          contact_info: dict | None = None, docno: str = "", local: bool | None = None,
          today: date | None = None, n_attach: int | None = None) -> str:
    """공문 본문(검토 메모 없음)."""
    cfg = cfg or _config.Config()
    m = v["meta"]
    grade = v["grade"]
    if grade not in TYPE_BY_GRADE:
        raise ValueError(f"{nid}: 등급 '{grade}' 은 공문 대상이 아닙니다.")
    vtype, law_keys = TYPE_BY_GRADE[grade]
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

    L = [f"문서번호  {docno or '(문서번호)'}", f"시행일자  {t.strftime('%Y. %m. %d.')}"]
    if to == "sme":
        L += ["수신  관할 지방중소벤처기업청장", "(경유)",
              f"제목  공공기관 입찰공고의 중소기업제품 구매 관련 법령 위반 의심 사항 신고 ({agency})", ""]
        intro = (
            f"아래 입찰공고에서 관계 법령에 맞지 않는 것으로 보이는 사항을 확인하여 신고하오니, "
            f"「중소기업제품 구매촉진 및 판로지원에 관한 법률」 제21조에 따라 해당 공공기관에 대한 개선 권고 등 필요한 조치를 검토하여 주시기 바랍니다."
        )
    else:
        L += [f"수신  {agency} 계약담당 부서장"]
        L += contact_lines(ci, agency)
        L += ["(경유)", f"제목  입찰공고 규격 관련 시정 요청 ({m.get('bidNtceNm', '')})", ""]
        intro = "귀 기관의 아래 입찰공고에서 관계 법령에 맞지 않는 것으로 보이는 사항을 확인하여 시정을 요청드립니다."
    L += [f"1. {intro}", "", "2. 대상 공고"]
    no, order = nid.rsplit("-", 1)
    L += [
        f"  가. 공고번호: {no} (차수 {order})",
        f"  나. 공고명: {m.get('bidNtceNm', '')}",
        f"  다. 수요기관: {agency}",
        f"  라. 게시일시: {m.get('bidNtceDt', '')}",
    ]
    if comp:
        L.append(f"  마. 중소기업자간 경쟁제품 해당 품목: {', '.join(comp)}")
    L += ["", "3. 확인된 사항"]
    k = 0
    dq = _direct_quote(v)
    if grade in ("A", "B") and dq:
        k += 1
        L.append(f"  {_ITEM[k-1]}. 본 공고는 입찰 참가자격으로 직접생산 확인을 요구하고 있습니다.")
        L.append(f"     - [{dq[0]}] \"…{dq[1][:200]}…\"{source_note(dq[0])}")
    elif grade == "A" and v.get("mfg_only"):
        k += 1
        L.append(f"  {_ITEM[k-1]}. 본 공고는 입찰 참가자격을 제조물품 등록 업체로 제한하고 있습니다.")
    if grade == "M":
        k += 1
        L.append(
            f"  {_ITEM[k-1]}. 구매 품목이 중소기업자간 경쟁제품으로 지정되어 있으나, 공고문과 첨부 문서에서 "
            "중소기업자간 경쟁입찰 적용이나 직접생산 확인 요구를 확인할 수 없습니다."
        )
    if quotes and grade != "M":
        k += 1
        lead = "그런데 첨부" if k > 1 else "본 공고의 첨부"
        L.append(f"  {_ITEM[k-1]}. {lead} 문서에 특정 제조사의 상표·모델이 다음과 같이 기재되어 있습니다.")
        for h in quotes:
            L.append(f"     - [{h['source']}] ({hit_tag(h)}) \"…{h['snippet'][:230]}…\"{source_note(h['source'])}")
    L += ["", "4. 관계 법령"]
    for i, key in enumerate(law_keys):
        name, text = LAW[key]
        L.append(f"  {_ITEM[i]}. {name}: {text}")
    L += ["", "5. 요청 사항"]
    if to == "sme":
        L.append("  가. 해당 공공기관에 대한 사실 확인 및 개선 권고")
        L.append("  나. 처리 결과 회신")
    elif grade == "M":
        L.append("  가. 중소기업자간 경쟁입찰 및 직접생산 확인을 적용하여 정정공고하거나, 예외 사유에 해당하는 경우 그 근거를 회신하여 주시기 바랍니다.")
    else:
        L.append("  가. 특정 상표·모델 지정을 삭제하고 성능·규격 기준으로 정정공고하여 주시기 바랍니다.")
        L.append("  나. 특정 제품이 반드시 필요한 사유가 있는 경우 그 근거를 회신하여 주시기 바랍니다.")
    if to != "sme":
        dl = cfg.reply_deadline(t) or "(    년   월   일)"
        L.append(f"  {'나다'[grade != 'M']}. 회신 기한: {dl}")
    n = n_attach if n_attach is not None else 1
    L += ["", f"붙임  해당 공고 첨부 문서의 관련 부분 사본 {max(n, 1)}부.  끝.", ""]
    L += [f"발신  {s.name or '(발신 명의)'}"]
    who = " ".join(x for x in (s.org if s.org and s.org not in s.name else "", s.dept, s.person) if x)
    tel = " / ".join(x for x in (f"전화 {s.phone}" if s.phone else "", f"팩스 {s.fax}" if s.fax else "",
                                 s.email) if x)
    L.append(f"담당  {who or '(성명)'} / {tel or '(연락처)'}")
    if s.address:
        L.append(f"주소  {s.address}")
    return "\n".join(L)


# ---------------------------------------------------------------- 검토 메모


def review_memo(nid: str, v: dict, *, local: bool, basis: str, contact_info: dict, cfg: _config.Config,
                attachments: list[dict], letters: list[str], deadline: str = "") -> str:
    grade = v["grade"]
    vtype = TYPE_BY_GRADE.get(grade, ("", []))[0]
    quotes = _quotes(v)
    m = v.get("meta") or {}
    L = [f"# 검토 메모 — {nid}", "", "이 파일은 공문에 넣지 않는다. 송부 전 사람이 확인한다. 자동 발송(send.enabled=true)이면 보류 사유가 없는 건은 사람 확인 없이 나간다 — `python -m g2b send --check` 로 미리 본다.", "",
         f"- 등급: {grade} ({vtype})", f"- 공고명: {m.get('bidNtceNm', '')}", f"- 수요기관: {m.get('dminsttNm', '')} / 공고기관: {m.get('ntceInsttNm', '')}"]
    if deadline:
        L.append(f"- 입찰 마감: {deadline}")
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
    blanks = [n for n, val in (("발신 명의", cfg.sender.name), ("담당자", cfg.sender.person),
                               ("연락처", cfg.sender.phone or cfg.sender.email), ("회신 기한", cfg.letter.reply_days),
                               ("문서번호 규칙", cfg.letter.docno_format)) if not val]
    if blanks:
        L.append(f"- [ ] config.toml 에 없어 빈칸으로 둔 항목: {', '.join(blanks)}")
    refs = [x.split("  ", 1)[1] for x in contact_lines(contact_info)]
    L.append(f"- [ ] 수신처 담당: {' / '.join(refs) or '(상세 응답에 없음 — 기관 누리집에서 확인)'}")
    if any(OUTSIDE.match(s or "") for s in cited_sources(v)):
        L.append("- [ ] 사전규격·발주계획 단계 첨부를 인용했다. 확정 공고 첨부에도 같은 문구가 있는지 확인한다.")
    if v.get("attach_state") and v["attach_state"] != "받음":
        L.append(f"- [ ] 첨부 상태: {v['attach_state']} — 근거가 빠졌을 수 있다.")
    if v.get("parse_errors"):
        L.append(f"- [ ] 읽지 못한 첨부 {len(v['parse_errors'])}건: " + "; ".join(e[:60] for e in v["parse_errors"][:5]))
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


def _walk_raw(folder: Path):
    """(표시 이름, 원본 위치 설명, bytes 공급자) — ZIP 안(중첩 포함)의 파일까지."""
    def from_zip(data: bytes, where: str, depth: int):
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            return
        with z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                name = _zip_name(info)
                b = z.read(info)
                yield name, f"{where} 안의 {name}", b
                if depth < 3 and name.lower().endswith(".zip"):
                    yield from from_zip(b, f"{where} 안의 {name}", depth + 1)

    if not folder.exists():
        return
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        b = p.read_bytes()
        yield p.name, p.name, b
        if zipfile.is_zipfile(p):
            yield from from_zip(b, p.name, 1)


def collect_attachments(nid: str, sources: list[str], dest: Path, raw_dir: Path | None = None) -> list[dict]:
    """인용한 파일을 data/raw/<nid>/ 에서 찾아 dest 로 복사(ZIP 안이면 꺼낸다)."""
    raw_dir = raw_dir or (RAW / nid)
    want = {s: None for s in sources}
    for name, origin, data in _walk_raw(raw_dir):
        for s in want:
            if want[s] is None and (name == s or Path(name).name == s or Path(name).name == Path(s).name):
                want[s] = (origin, data)
    out = []
    if any(want.values()):
        dest.mkdir(parents=True, exist_ok=True)
    for s, hit in want.items():
        if not hit:
            out.append({"source": s, "saved": "", "origin": ""})
            continue
        origin, data = hit
        fn = s.replace("/", "_") or "file"
        target = dest / fn
        target.write_bytes(data)
        out.append({"source": s, "saved": str(target.relative_to(ROOT) if target.is_relative_to(ROOT) else target),
                    "origin": origin if origin != s else ""})
    return out


# ---------------------------------------------------------------- DOCX


def write_docx(text: str, path: Path) -> bool:
    """공문 본문을 DOCX로. python-docx 가 없으면 False."""
    try:
        from docx import Document
        from docx.oxml.ns import qn
        from docx.shared import Pt
    except ImportError:
        return False
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name = "바탕"
    st.font.size = Pt(11)
    rpr = st.element.get_or_add_rPr()
    rpr.get_or_add_rFonts().set(qn("w:eastAsia"), "바탕")
    for line in text.split("\n"):
        stripped = line.lstrip(" ")
        para = doc.add_paragraph()
        para.paragraph_format.space_after = Pt(2)
        if len(line) > len(stripped):
            para.paragraph_format.left_indent = Pt(5.5 * (len(line) - len(stripped)))
        run = para.add_run(stripped)
        if stripped.startswith("제목"):
            run.bold = True
            run.font.size = Pt(13)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return True


# ---------------------------------------------------------------- 묶어서 저장


def write_letters(nid: str, v: dict, targets=("agency",), cfg: _config.Config | None = None, *,
                  docno: str = "", out_root: Path | None = None, today: date | None = None) -> dict:
    """공문(md, docx) + review.md + attachments/ 를 data/letters/<nid>/ 에 쓴다. 경로 dict 반환."""
    cfg = cfg if cfg is not None else _config.load()
    if v.get("grade") not in TYPE_BY_GRADE:
        raise ValueError(f"{nid}: 등급 '{v.get('grade')}' 은 공문 대상이 아닙니다.")
    folder = (out_root or OUT) / nid
    folder.mkdir(parents=True, exist_ok=True)
    detail = load_detail(nid)
    notice = load_notice(nid)
    meta = {**notice, **{k: val for k, val in (v.get("meta") or {}).items() if val}}
    local, basis = regime(meta, detail)
    ci = contact(nid, notice, detail)
    atts = collect_attachments(nid, cited_sources(v), folder / "attachments")
    n_att = sum(1 for a in atts if a["saved"]) or 1
    paths = {"dir": str(folder), "letters": [], "docx": [], "attachments": atts}
    for to in targets:
        body = build(nid, v, to, cfg, contact_info=ci, docno=docno, local=local, today=today, n_attach=n_att)
        md = folder / f"letter_{to}.md"
        md.write_text(body + "\n")
        paths["letters"].append(str(md))
        dx = folder / f"letter_{to}.docx"
        if write_docx(body, dx):
            paths["docx"].append(str(dx))
    deadline = clean_html((detail.get("dmItemMap") or {}).get("slprRcptDdlnDt"))
    memo = review_memo(nid, v, local=local, basis=basis, contact_info=ci, cfg=cfg, attachments=atts,
                       letters=[Path(p).name for p in paths["letters"] + paths["docx"]], deadline=deadline)
    (folder / "review.md").write_text(memo)
    paths["review"] = str(folder / "review.md")
    return paths


def main():
    ap = argparse.ArgumentParser(prog="g2b letter", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("nid")
    ap.add_argument("--to", choices=["agency", "sme", "both"], default="agency")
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
    targets = ("agency", "sme") if a.to == "both" else (a.to,)
    p = write_letters(a.nid, f[a.nid], targets, _config.load(a.config), docno=docno)
    for x in p["letters"] + p["docx"] + [p["review"]]:
        print(x)
    for at in p["attachments"]:
        print(f"  붙임: {at['source']} → {at['saved'] or '찾지 못함'}")


if __name__ == "__main__":
    main()
