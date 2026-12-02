"""공문 수신 이메일 결정(S-4).

순서: 나라장터 담당자 정보(contact.email) → 공고문·규격서 본문에서 뽑은 담당자 주소(계약·공고 담당 우선) → config [send.recipients].
각 결과에는 출처(source_kind), 근거(문서·문맥), 기관 도메인 일치 여부와 그 이유를 남긴다.

자동 발송(실제 수신자)은 출처가 나라장터 담당자 정보 또는 공고 문서이고, 주소 도메인이 그 기관의 도메인과 일치할 때만 허용한다.
기관 도메인 판단: (1) 같은 기관의 나라장터 담당자 이메일 도메인(수집분 전체에서 학습), (2) config [send.agency_domains],
(3) 국가기관·지자체·교육청·학교는 정부 공용 도메인(korea.kr, *.go.kr). 개인 메일(gmail·naver 등)은 후보로만 두고 표시한다.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
TEXT = DATA / "text" / "g2b"
NOTICES = DATA / "notices.jsonl"
PARSE_CACHE = DATA / "parse_cache"

# 주소 규칙은 send 와 공유한다(valid_address). 본문에서는 구분자 사이의 토큰 전체를 검사하고,
# 지원하지 않는 문자(작은따옴표 등)가 섞인 토큰은 일부만 잘라 쓰지 않고 버린다.
ADDRESS = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._%+-]*[A-Za-z0-9_%+-])?@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")
TOKEN = re.compile(r"[^\s<>()\[\]{},;:：\"“”「」『』〈〉《》]+@[^\s<>()\[\]{},;:：\"“”「」『』〈〉《》]+")
EMAIL = ADDRESS  # 예전 이름(전체 일치 검사용)


def valid_address(addr: str) -> bool:
    a = (addr or "").strip()
    return bool(a and ADDRESS.match(a) and ".." not in a)


def find_addresses(text: str):
    """(주소, 시작, 끝). 토큰 앞의 한글 등 비ASCII 는 떼고, 끝의 문장부호는 뗀다. 나머지가 규칙에 안 맞으면 버린다."""
    for m in TOKEN.finditer(text or ""):
        tok, start = m.group(0), m.start()
        lead = re.match(r"^[^\x00-\x7f]+", tok)
        if lead:
            tok, start = tok[lead.end():], start + lead.end()
        tok = tok.rstrip(".,;)]}>'’”")
        if valid_address(tok):
            yield tok, start, start + len(tok)
PERSONAL = {"gmail.com", "naver.com", "hanmail.net", "daum.net", "nate.com", "kakao.com", "hotmail.com", "outlook.com",
            "icloud.com", "yahoo.com", "yahoo.co.kr", "live.com", "empas.com", "paran.com", "dreamwiz.com", "korea.com"}
# 기관 담당자가 아닌 안내용 주소(전자세금계산서·조달청 고객센터 등)
SERVICE = re.compile(r"@(?:hometax\.go\.kr|nts\.go\.kr|g2b\.go\.kr|smpp\.go\.kr|kisa\.or\.kr|example\.(?:com|kr|org))$", re.I)
GOV_SHARED = re.compile(r"(?:^|\.)korea\.kr$|\.go\.kr$", re.I)
PUBLIC_SUFFIX = re.compile(r"\.(?:go|or|re|ac|mil|kr)\.kr$|(?:^|\.)korea\.kr$|\.co\.kr$", re.I)
# 정부 공용 도메인(korea.kr, *.go.kr)을 쓰는 기관 유형(institution.classify 의 kind). 공공기관·공기업은 제외.
GOV_KIND = re.compile(r"^(?:국가기관|지방자치단체|교육청·공립학교|지자체 소속 병원)$")

# 문맥 단서(주소 앞 60자 안)
ROLE_CUES = [
    ("contract", re.compile(r"계약\s*(?:담당|관련|문의|부서)|입찰\s*(?:담당|관련|문의)|입찰담당자|계약담당자")),
    ("pbanc", re.compile(r"공고\s*(?:담당|관련|문의)|규격\s*(?:문의|담당|관련)|사전규격|의견서|이의")),
    ("demand", re.compile(r"수요기관|사업\s*담당|기술\s*(?:담당|문의)|사업부서|발주부서|과업\s*담당")),
]
CONTACT_CUE = re.compile(r"담당|문의|이메일|e-?mail|전자우편|메일|연락처|접수", re.I)
NOT_RECIPIENT = re.compile(r"세금계산서|낙찰자|입찰자\s*의|업체\s*의|제출자|대표\s*이메일\s*을\s*기재|작성\s*예시|"
                           r"관련\s*단체|작성\s*기관|제정|개정|표준|기준\s*관리|KCS|KDS|협회|학회|조합")
GENERIC_BOX = re.compile(r"^(?:webmaster|admin|administrator|master|postmaster|noreply|no-reply|help|helpdesk|root|web)@", re.I)
SKIP_DOC_TYPES = {"regulation", "component_list", "reference", "standard", "form"}  # detect.classify_doc 결과 중 담당자 주소가 아닌 문서
ROLE_WEIGHT = {"contract": 3.0, "pbanc": 2.5, "demand": 1.5, "contact": 1.0, "unknown": 0.0}


def domain_of(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower().strip(".")


def is_personal(addr: str) -> bool:
    return domain_of(addr) in PERSONAL


def _norm_name(s: str) -> str:
    return re.sub(r"[\s()（）㈜]|주식회사", "", s or "")


def standard_contact_emails(detail: dict | None) -> set[str]:
    """표준 상세의 수요기관 담당자 항목(dmItemList2)에 실제로 있는 이메일. 비표준 응답(_raw)에서 찾은 주소는 넣지 않는다."""
    out = set()
    for it in ((detail or {}).get("dmItemList2") or []):
        e = str((it or {}).get("eml") or "").strip().lower()
        if valid_address(e):
            out.add(e)
    return out


def _detail(nid: str) -> dict:
    p = DATA / "detail" / f"{nid}.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=1)
def _learned() -> tuple[dict, dict]:
    """수집분 전체의 나라장터 담당자 이메일 → {기관명: {도메인}}, {기관코드: {도메인}}.
    표준 상세의 담당자 항목으로 확인된 주소만 배운다(비표준 응답의 임의 주소는 제외)."""
    by_name, by_code = {}, {}
    if not NOTICES.exists():
        return by_name, by_code
    for line in NOTICES.read_text().splitlines():
        if not line.strip():
            continue
        try:
            j = json.loads(line)
        except json.JSONDecodeError:
            continue
        c = j.get("contact") or {}
        verified = standard_contact_emails(_detail(f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"))
        for addr in (c.get("email"),):
            if not addr or not valid_address(str(addr)) or is_personal(str(addr)) or SERVICE.search(str(addr)):
                continue
            if str(addr).strip().lower() not in verified:
                continue
            d = domain_of(str(addr))
            for name in {j.get("dminsttNm"), c.get("inst")} - {None, ""}:
                by_name.setdefault(_norm_name(name), set()).add(d)
            if j.get("dminsttCd"):
                by_code.setdefault(str(j["dminsttCd"]), set()).add(d)
    return by_name, by_code


def reset_cache():
    _learned.cache_clear()


def agency_domains(agency: str, code: str = "", extra: dict | None = None) -> set[str]:
    by_name, by_code = _learned()
    out = set(by_name.get(_norm_name(agency), set())) | set(by_code.get(str(code), set()) if code else set())
    for k, v in (extra or {}).items():
        if _norm_name(k) == _norm_name(agency) or (code and str(k) == str(code)):
            out |= {x.lower() for x in (v if isinstance(v, list) else [v])}
    return out


SHARED_MAILBOX = re.compile(r"(?:^|\.)korea\.kr$", re.I)  # 모든 공무원이 쓰는 공용 메일 — 기관을 특정하지 못한다


def agency_tokens(agency: str) -> list[str]:
    """문맥에서 기관을 알아볼 이름 조각(공백 단위 3자 이상, 마지막 조각 우선)."""
    toks = [t for t in re.split(r"\s+", agency or "") if len(re.sub(r"\W", "", t)) >= 3]
    return list(reversed(toks)) or ([agency] if agency else [])


def domain_match(addr: str, *, agency: str, code: str = "", inst: dict | None = None, known: set[str] | None = None,
                 extra: dict | None = None, context: str | None = None) -> tuple[bool, str]:
    """(이 기관의 도메인과 일치, 이유).

    이 기관의 확인된 도메인(같은 기관의 나라장터 표준 담당자 주소·config [send.agency_domains])일 때만 일치로 본다.
    다른 기관의 *.go.kr 은 일치가 아니다. 공용 메일(korea.kr)은 도메인이 맞아도 문맥(context)에 이 기관 이름이 있어야 한다."""
    d = domain_of(addr)
    if is_personal(addr):
        return False, f"개인 메일({d})"
    if SERVICE.search(addr):
        return False, f"안내용 주소({d})"
    doms = agency_domains(agency, code, extra) | (known or set())
    if any(d == x or d.endswith("." + x) for x in doms):
        if SHARED_MAILBOX.search(d) and context is not None:
            ctx = re.sub(r"\s+", "", context)
            if not any(re.sub(r"\s+", "", t) in ctx for t in agency_tokens(agency)):
                return False, f"공용 메일({d}) — 문맥에 이 기관 이름이 없어 이 기관 담당자인지 확인 불가"
        return True, f"이 기관의 확인된 도메인({d})"
    if PUBLIC_SUFFIX.search(d):
        return False, f"기관 도메인으로 보이나 이 기관의 확인된 도메인이 아님({d})"
    return False, f"기관 도메인 아님({d})"


# ---------------------------------------------------------------- 본문 추출


def _role(before: str) -> str:
    for role, rx in ROLE_CUES:
        if rx.search(before):
            return role
    return "contact" if CONTACT_CUE.search(before) else "unknown"


def extract(texts: list[tuple[str, str]], *, agency: str = "", code: str = "", inst: dict | None = None,
            known: set[str] | None = None, extra: dict | None = None, doc_types: dict | None = None) -> list[dict]:
    """(파일명, 텍스트) 목록에서 담당자 이메일 후보. 점수 높은 순.

    후보: {email, role, source, context, score, domain_ok, domain_why, personal}"""
    found: dict[str, dict] = {}
    for source, text in texts:
        if (doc_types or {}).get(source) in SKIP_DOC_TYPES:
            continue
        outside = bool(re.match(r"^(사전규격|발주계획)", source or ""))
        for addr, a0, a1 in find_addresses(text or ""):
            addr = addr.lower()
            if SERVICE.search(addr) or GENERIC_BOX.match(addr):
                continue
            before = re.sub(r"\s+", " ", text[max(0, a0 - 60) : a0])
            after = re.sub(r"\s+", " ", text[a1 : a1 + 20])
            if NOT_RECIPIENT.search(before[-40:]):
                continue
            role = _role(before)
            ok, why = domain_match(addr, agency=agency, code=code, inst=inst, known=known, extra=extra,
                                   context=before + " " + after)
            score = ROLE_WEIGHT[role] + (3.0 if ok else 0.0) + (0.5 if PUBLIC_SUFFIX.search(domain_of(addr)) else 0.0) \
                - (3.0 if is_personal(addr) else 0.0) - (0.5 if outside else 0.0)
            cur = found.get(addr)
            if cur is None or score > cur["score"]:
                found[addr] = {"email": addr, "role": role, "source": source, "context": (before[-50:] + "▶" + addr + after)[:120],
                               "score": round(score, 2), "domain_ok": ok, "domain_why": why, "personal": is_personal(addr),
                               "outside": outside}
            if cur is not None:
                found[addr]["mentions"] = cur.get("mentions", 1) + 1
    for c in found.values():
        c["score"] = round(c["score"] + min(c.get("mentions", 1) - 1, 3) * 0.3, 2)
    return sorted(found.values(), key=lambda c: (-c["score"], c["email"]))


def notice_texts(nid: str) -> list[tuple[str, str]]:
    """문서 단위 텍스트: 파싱 캐시(ZIP 안 파일별, detect 의 doc_types 와 같은 이름) → 텍스트 캐시(파일별) 순."""
    pc = PARSE_CACHE / f"g2b__{nid}.json"
    if pc.exists():
        try:
            docs = json.loads(pc.read_text()).get("docs") or []
            if docs:
                return [(str(d[0]), str(d[1])) for d in docs]
        except (OSError, ValueError):
            pass
    d = TEXT / nid
    out = []
    if d.is_dir():
        for p in sorted(d.glob("*.txt")):
            try:
                out.append((p.name[:-4], p.read_text(errors="replace")))
            except OSError:
                continue
    return out


def resolve(nid: str, finding: dict | None, cfg, *, contact: dict | None = None, notice: dict | None = None,
            texts: list[tuple[str, str]] | None = None, detail: dict | None = None) -> dict:
    """수신 주소 결정.

    반환: {email, source_kind: g2b_contact|document|config|"", source, role, domain_ok, domain_why, personal,
          auto_ok(자동 발송 허용), why(설명), candidates(본문 후보 상위 5)}"""
    from . import letter

    f = finding or {}
    meta = f.get("meta") or {}
    if contact is None:
        try:
            contact = letter.contact(nid) or {}
        except Exception:  # noqa: BLE001
            contact = {}
    if notice is None:
        try:
            notice = letter.load_notice(nid) or {}
        except Exception:  # noqa: BLE001
            notice = {}
    agency = meta.get("dminsttNm") or notice.get("dminsttNm") or contact.get("inst") or ""
    code = str(notice.get("dminsttCd") or "")
    inst = f.get("institution")
    extra = getattr(cfg.send, "agency_domains", {}) or {}
    valid = lambda a: valid_address(a or "")  # noqa: E731
    if detail is None:
        try:
            detail = letter.load_detail(nid) or {}
        except Exception:  # noqa: BLE001
            detail = {}
    verified = standard_contact_emails(detail)
    c_email = (contact.get("email") or "").strip()
    c_verified = valid(c_email) and c_email.lower() in verified
    known = {domain_of(c_email)} if c_verified and not is_personal(c_email) else set()
    cands = extract(texts if texts is not None else notice_texts(nid), agency=agency, code=code, inst=inst,
                    known=known, extra=extra, doc_types=f.get("doc_types"))
    out = {"email": "", "source_kind": "", "source": "", "role": "", "domain_ok": False, "domain_why": "",
           "personal": False, "auto_ok": False, "why": "", "candidates": cands[:5]}
    if valid(c_email):
        addr = c_email
        ok = c_verified and not is_personal(addr) and not SERVICE.search(addr)
        why = ("나라장터 표준 상세의 수요기관 담당자 주소" if ok else
               f"개인 메일({domain_of(addr)})" if is_personal(addr) else
               "나라장터 상세의 표준 담당자 항목에서 확인되지 않은 주소(비표준 응답 등) — 후보로만")
        out.update(email=addr, source_kind="g2b_contact", source="나라장터 수요기관 담당자 정보", role="demand",
                   domain_ok=ok, domain_why=why, personal=is_personal(addr))
    else:
        # 계약·공고 담당 문맥의 주소 → 기관 도메인이 맞는 담당자 주소 순. 그 밖의 주소는 후보로만 보여 준다(잘못 보내지 않게).
        pick = next((c for c in cands if c["role"] in ("contract", "pbanc") and not c["personal"]), None) \
            or next((c for c in cands if c["domain_ok"] and c["role"] != "unknown" and not c["personal"]), None)
        if pick:
            out.update(email=pick["email"], source_kind="document", source=f"공고 문서 [{pick['source']}] {pick['context']}",
                       role=pick["role"], domain_ok=pick["domain_ok"], domain_why=pick["domain_why"],
                       personal=pick["personal"])
        else:
            for k in (meta.get("dminsttNm"), notice.get("dminsttNm"), contact.get("inst"), notice.get("dminsttCd")):
                addr = cfg.send.recipients.get(str(k or "").strip()) if k else None
                if addr and valid(addr):
                    out.update(email=addr.strip(), source_kind="config", source=f"config [send.recipients] '{k}'",
                               role="config", domain_ok=False, domain_why="사람이 지정한 주소(자동 발송 대상 아님)",
                               personal=is_personal(addr))
                    break
    if not out["email"]:
        out["why"] = "수신 주소 없음(나라장터 담당자 정보·공고 문서·config 어디에도 없음)"
    elif out["source_kind"] == "document" and out["role"] == "unknown":
        out["why"] = f"{out['source']} — 담당자 문맥(담당·문의·계약·이메일) 없이 적힌 주소"
    elif out["source_kind"] in ("g2b_contact", "document") and out["domain_ok"] and not out["personal"]:
        out["auto_ok"] = True
        out["why"] = f"{out['source']} — {out['domain_why']}"
    else:
        out["why"] = f"{out['source']} — {out['domain_why']}"
    return out


def coverage(findings: dict, cfg, grades=("A", "T", "S", "M")) -> dict:
    """수집분 전체·후보 등급별 수신 주소 확보율."""
    from . import letter

    notices = {}
    if NOTICES.exists():
        for line in NOTICES.read_text().splitlines():
            if line.strip():
                try:
                    j = json.loads(line)
                    notices[f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"] = j
                except json.JSONDecodeError:
                    pass
    rows = {}
    for nid, n in notices.items():
        f = findings.get(nid) or {"meta": {"dminsttNm": n.get("dminsttNm")}}
        try:
            ci = letter.contact(nid, n)
        except Exception:  # noqa: BLE001
            ci = {}
        rows[nid] = (f.get("grade", "-"), resolve(nid, f, cfg, contact=ci, notice=n))

    def stat(sel):
        n = len(sel)
        g = sum(1 for _, r in sel if r["source_kind"] == "g2b_contact")
        any_ = sum(1 for _, r in sel if r["email"])
        auto = sum(1 for _, r in sel if r["auto_ok"])
        doc = sum(1 for _, r in sel if r["source_kind"] == "document")
        return {"n": n, "contact_only": g, "with_document": any_, "document_added": doc, "auto_ok": auto}

    out = {"all": stat(list(rows.values()))}
    for g in grades:
        out[g] = stat([v for v in rows.values() if v[0] == g])
    return out


def main(argv=None):
    """python -m g2b recipients [--nid ID ...] [--coverage] [--unverified]"""
    import argparse

    from . import cases as C
    from . import config as _config

    ap = argparse.ArgumentParser(prog="g2b recipients", description="공문 수신 이메일 결정 근거·확보율")
    ap.add_argument("--nid", nargs="+", help="이 공고들의 수신 주소와 후보")
    ap.add_argument("--coverage", action="store_true", help="수집분 전체·후보 등급별 확보율")
    ap.add_argument("--unverified", action="store_true",
                    help="공고 문서에서 찾았으나 기관 도메인을 확인하지 못한 주소 — config [send.agency_domains] 후보")
    a = ap.parse_args(argv)
    cfg = _config.load()
    findings = C._findings()
    if a.coverage or not (a.nid or a.unverified):
        cov = coverage(findings, cfg)
        for k, v in cov.items():
            n = v["n"] or 1
            print(f"{'전체' if k == 'all' else k + ' 후보':6} {v['n']:4}건  나라장터 담당자 이메일 {v['contact_only']:3} ({v['contact_only'] / n:4.0%})"
                  f"  + 공고 문서 → {v['with_document']:3} ({v['with_document'] / n:4.0%})  자동 발송 가능 주소 {v['auto_ok']:3} ({v['auto_ok'] / n:4.0%})")
    for nid in a.nid or []:
        r = resolve(nid, findings.get(nid), cfg)
        print(f"{nid}: {r['email'] or '없음'} [{r['source_kind'] or '-'}] {'자동 발송 가능' if r['auto_ok'] else '자동 발송 불가'}")
        print(f"  근거: {r['why']}")
        for c in r["candidates"]:
            print(f"  후보 {c['score']:5.1f} {c['email']} ({c['role']}, {c['domain_why']}) — {c['context'][:80]}")
    if a.unverified:
        agg: dict[tuple, int] = {}
        if NOTICES.exists():
            for line in NOTICES.read_text().splitlines():
                if not line.strip():
                    continue
                j = json.loads(line)
                nid = f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"
                r = resolve(nid, findings.get(nid) or {"meta": {"dminsttNm": j.get("dminsttNm")}}, cfg, notice=j)
                if r["source_kind"] == "document" and not r["domain_ok"] and not r["personal"]:
                    key = (j.get("dminsttNm") or "", domain_of(r["email"]))
                    agg[key] = agg.get(key, 0) + 1
        print("# 확인 후 config.toml [send.agency_domains] 에 넣으면 그 기관의 공고 문서 주소를 자동 발송에 쓸 수 있다")
        for (ag, d), n in sorted(agg.items(), key=lambda x: -x[1]):
            print(f'"{ag}" = ["{d}"]   # 공고 {n}건')
