"""사전규격 단계(S-6): 사전규격 공개 공고의 A·T·S 후보 → '사전규격 의견' 사건, 규격 의견서 초안, 본 공고와 연결해 반영 여부 판정.

- 의견 등록은 나라장터 로그인이 필요해 자동화하지 않는다(이메일 발송 대상도 아님) → '수동 등록 필요'.
  사람이 나라장터 사전규격 의견란에 opinion.txt 를 붙여 넣고 `python -m g2b cases sent <id> --via 나라장터 사전규격 의견` 으로 기록.
- 의견 마감일(공개 종료일)을 사건에 넣고 일일 요약 맨 위에 마감 임박순으로 보인다.
- 본 공고 연결: 수집 쪽이 주는 키(notices 의 stage·연결 키, 본 공고 상세의 bfSpecRegNo) → 없으면 기관명·사업명·품목으로 느슨하게.
- 반영 여부: 사전규격 텍스트와 본 공고 텍스트를 diff_summary 로 비교(문제 문구가 빠졌으면 반영).

수집 쪽 연결 지점(browser.py, 2026-11-30 확인):
  사전규격 행(notices.jsonl): bidNtceNo = "PS-" + 등록번호, stage == "사전규격", prespecNo/linkKey(등록번호), oderPlanNo,
    opinionDeadline/opinionDeadlineDt(의견 마감), itemNos(세부품명번호)
  본 공고: browser.link_from_notice_detail(상세) → {prespecNo, oderPlanNo, linkKey}(dmItemMap.bfSpecRegNo·_workPrgs·발주계획)
  키가 비어 있으면 기관·사업명·품목 유사도로 느슨하게 잇는다.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

from . import config as _config

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
STAGE = "사전규격"
KIND = "사전규격 의견"
GRADES = ("A", "T", "S")
# 의견 마감(공개 종료) 일시로 쓸 수 있는 키 — 수집 쪽 이름이 정해지면 맨 앞에 둔다
OPINION_KEYS = ("opinionDeadline", "opinionDeadlineDt", "opinion_deadline", "opnnRegDdlnDt", "opninRgstClseDt", "bfSpecRlsEndDt", "rlsEndDt", "rgstClseDt",
                "bfSpecDdlnDt", "pbancEndDt", "rcptDdlnDt")
# 사전규격 ↔ 본 공고 연결 키
LINK_KEYS = ("linked_bid", "linkedBidNtceNo", "bidNtceNo_link", "relatedBidNtceNo", "bidPbancNo")
PRESPEC_NO_KEYS = ("prespecNo", "linkKey", "bfSpecRegNo", "bfSpecNo", "prespec_no", "bfSpecRgstNo")
OPINION_MAX = 2000  # 의견란 붙여 넣기 분량(정확한 한도 미확인 — 사람이 확인)


def is_prespec(meta: dict | None) -> bool:
    return (meta or {}).get("stage") == STAGE


def _clean(s) -> str:
    import html

    return re.sub(r"<[^>]+>", "", html.unescape(html.unescape(str(s or "")))).strip()


def opinion_deadline(meta: dict | None, detail: dict | None = None) -> str:
    """의견 마감(공개 종료) 일시. 없으면 ""."""
    meta, detail = meta or {}, detail or {}
    for src in (meta, detail.get("dmItemMap") or {}, detail.get("dlBfSpecM") or {}, detail):
        if not isinstance(src, dict):
            continue
        for k in OPINION_KEYS:
            if src.get(k):
                return str(src[k])
    for src in (detail.get("dlBfSpecM") or {},):  # 이름은 모르지만 마감·종료를 뜻하는 키
        if isinstance(src, dict):
            for k, v in src.items():
                if v and re.search(r"(?:Ddln|ClseDt|EndDt)$", k):
                    return str(v)
    return ""


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", _clean(s)) if not re.fullmatch(r"\d+", w)} - {
        "구매", "사전규격", "공개", "입찰", "공고", "물품", "제조", "설치", "납품", "사업"}


def _items(detail: dict | None, meta: dict | None = None) -> set[str]:
    out = {str(i.get("dtlsPrnmNo")) for i in ((detail or {}).get("dmItemItemList") or []) if i.get("dtlsPrnmNo")}
    out |= {str(x) for x in ((meta or {}).get("itemNos") or []) if x}
    return out


def bid_link_keys(meta: dict, detail: dict) -> tuple[set[str], str]:
    """본 공고 쪽 (사전규격 등록번호들, 발주계획번호)."""
    nos = {str(meta.get(k)) for k in PRESPEC_NO_KEYS if meta.get(k)}
    plan = ""
    try:
        from .browser import link_from_notice_detail

        lk = link_from_notice_detail(detail or {})
        nos |= {str(lk[k]) for k in ("prespecNo", "linkKey") if lk.get(k)}
        plan = str(lk.get("oderPlanNo") or "")
    except Exception:  # noqa: BLE001 — 수집 모듈이 바뀌어도 상세 필드로 직접 본다
        dm = (detail or {}).get("dmItemMap") or {}
        if dm.get("bfSpecRegNo"):
            nos.add(str(dm["bfSpecRegNo"]))
        plan = str(dm.get("oderPlanUntyNo") or dm.get("oderPlanNo") or "")
    return nos, plan


def _norm(s: str) -> str:
    return re.sub(r"\s|㈜|\(주\)|주식회사", "", _clean(s))


def link_bid(pre_nid: str, pre_meta: dict, notices: dict[str, dict], details: callable, *, min_sim: float = 0.5) -> tuple[str, str]:
    """사전규격 공고에 해당하는 본 공고(id, 근거). 없으면 ("", "")."""
    pre_no = pre_nid.rsplit("-", 1)[0]
    pre_nos = {pre_no} | {str(pre_meta[k]) for k in PRESPEC_NO_KEYS if pre_meta.get(k)}
    for k in LINK_KEYS:  # 수집 쪽이 준 연결 키
        v = pre_meta.get(k)
        if v:
            for nid in notices:
                if nid.startswith(str(v)) and not is_prespec(notices[nid]):
                    return nid, f"수집 연결 키 {k}={v}"
    pre_d = details(pre_nid) or {}
    pre_items, pre_tok = _items(pre_d, pre_meta), _tokens(pre_meta.get("bidNtceNm", ""))
    pre_plan = str(pre_meta.get("oderPlanNo") or "")
    pre_ag = _norm(pre_meta.get("dminsttNm", ""))
    pre_dt = re.sub(r"\D", "", str(pre_meta.get("bidNtceDt") or ""))[:8]
    best, best_sc = "", 0.0
    for nid, m in notices.items():
        if is_prespec(m) or nid == pre_nid:
            continue
        d = details(nid) or {}
        nos, plan = bid_link_keys(m, d)
        if nos & pre_nos:
            return nid, f"본 공고의 사전규격 등록번호 {sorted(nos & pre_nos)[0]}"
        if pre_plan and plan and plan == pre_plan:
            return nid, f"같은 발주계획번호 {plan}"
        if _norm(m.get("dminsttNm", "")) != pre_ag or not pre_ag:
            continue
        dt = re.sub(r"\D", "", str(m.get("bidNtceDt") or ""))[:8]
        if pre_dt and dt and dt < pre_dt:
            continue
        tok = _tokens(m.get("bidNtceNm", ""))
        sim = len(tok & pre_tok) / max(1, len(tok | pre_tok))
        items = _items(d, m)
        if pre_items and items and not (pre_items & items):
            continue
        sc = sim + (0.2 if pre_items and items and pre_items & items else 0)
        if sim >= min_sim and sc > best_sc:
            best, best_sc = nid, sc
    return (best, f"기관·사업명 유사도 {best_sc:.2f}" + ("·품목 일치" if best and pre_items else "")) if best else ("", "")


# ---------------------------------------------------------------- 의견서 초안


def build_opinion(nid: str, v: dict, cfg: _config.Config, *, local: bool, deadline: str = "") -> tuple[str, str]:
    """(나라장터 의견란 평문, 공문 형식 의견서)."""
    from . import letter

    m = v.get("meta") or {}
    quotes = letter._quotes(v)
    law_keys = ["brand_local" if local else "brand"] + (["direct"] if v.get("grade") == "A" else [])
    title = m.get("bidNtceNm", "")
    agency = m.get("dminsttNm") or m.get("ntceInsttNm") or "(수요기관)"
    no = nid.rsplit("-", 1)[0]
    items = []
    for h in quotes:
        items.append(f"- [{h.get('source')}] ({letter.hit_tag(h)}) \"…{(h.get('snippet') or '')[:200]}…\"")
    laws = [f"- {letter.LAW[k][0]}: {letter.LAW[k][1]}" for k in law_keys]
    def compose(qs):
        return "\n".join([
            f"[사전규격 의견] {title}",
            "",
            f"1. 대상: 사전규격 등록번호 {no}, 수요기관 {agency}",
            "2. 의견: 공개된 규격서에 특정 제조사의 상표·모델이 다음과 같이 지정되어 있습니다.",
            *qs,
            "3. 근거",
            *laws,
            "4. 요청: 특정 상표·모델 지정을 삭제하고 성능·규격 기준으로 수정하거나, 품질·성능이 동등 이상인 제품을 인정하는 문구를 넣어 주시기 바랍니다.",
            "",
            f"제출: {cfg.sender.name or '(발신 명의)'} / {cfg.sender.person or '(담당자)'} / {cfg.sender.phone or cfg.sender.email or '(연락처)'}",
        ])

    keep = list(items)
    plain = compose(keep)
    while len(plain) > OPINION_MAX and len(keep) > 1:  # 분량이 넘치면 인용을 줄인다(법 조문은 자르지 않음)
        keep = keep[:-1]
        plain = compose(keep)
    today = date.today().strftime("%Y. %m. %d.")
    formal = "\n".join([
        f"시행일자  {today}",
        f"수신  {agency} 계약담당 부서장",
        "(경유)",
        f"제목  사전규격 공개 규격에 대한 의견 제출 ({title})",
        "",
        "1. 귀 기관이 공개한 아래 사전규격에 대하여 다음과 같이 의견을 제출합니다.",
        "",
        "2. 대상 사전규격",
        f"  가. 등록번호: {no}",
        f"  나. 사업명: {title}",
        f"  다. 수요기관: {agency}",
        f"  라. 의견 제출 기한: {deadline or '(공개 종료일 확인)'}",
        "",
        "3. 의견",
        "  가. 공개된 규격서에 특정 제조사의 상표·모델이 다음과 같이 지정되어 있습니다.",
        *["     " + x for x in items],
        "",
        "4. 관계 법령",
        *["  " + "가나다"[i] + ". " + x[2:] for i, x in enumerate(laws)],
        "",
        "5. 요청 사항",
        "  가. 특정 상표·모델 지정을 삭제하고 성능·규격 기준으로 수정하거나, 동등 이상 제품을 인정하는 문구를 넣어 주시기 바랍니다.",
        "  나. 본 공고 게시 전에 반영 여부를 알려 주시기 바랍니다.",
        "",
        f"발신  {cfg.sender.name or '(발신 명의)'}",
        f"담당  {cfg.sender.person or '(성명)'} / {cfg.sender.phone or cfg.sender.email or '(연락처)'}",
    ])
    return plain, formal


def write_opinion(nid: str, v: dict, cfg: _config.Config | None = None, *, out_root: Path | None = None) -> dict:
    """data/letters/<id>/ 에 opinion.txt(의견란 평문), opinion_letter.md/.docx, review.md, attachments/."""
    from . import letter

    cfg = cfg if cfg is not None else _config.load()
    folder = (out_root or letter.OUT) / nid
    folder.mkdir(parents=True, exist_ok=True)
    detail = letter.load_detail(nid)
    notice = letter.load_notice(nid)
    meta = {**notice, **{k: x for k, x in (v.get("meta") or {}).items() if x}}
    local, basis = letter.regime(meta, detail)
    dl = opinion_deadline(notice, detail)
    plain, formal = build_opinion(nid, v, cfg, local=local, deadline=dl)
    (folder / "opinion.txt").write_text(plain + "\n")
    (folder / "opinion_letter.md").write_text(formal + "\n")
    docx = folder / "opinion_letter.docx"
    letter.write_docx(formal, docx)
    atts = letter.collect_attachments(nid, letter.cited_sources(v), folder / "attachments")
    L = [f"# 검토 메모 — {nid} (사전규격 의견)", "",
         "**의견 등록은 자동으로 하지 않는다(나라장터 로그인 필요) — 수동 등록 필요.**",
         "1. 나라장터 사전규격 상세 → 의견 등록란에 `opinion.txt` 를 붙여 넣는다(분량 한도 확인).",
         f"2. 등록 후 `python -m g2b cases sent {nid} --via \"나라장터 사전규격 의견\"` 으로 기록한다.",
         "3. 본 공고가 올라오면 run 이 연결해 문제 문구가 빠졌는지(의견 반영) 확인한다.", "",
         f"- 등급: {v.get('grade')} / 신뢰도: {v.get('confidence', '-')} / 의견 마감: {dl or '(미상 — 공개 종료일 확인)'}",
         f"- 적용 법령: {'지방' if local else '국가'}계약(근거: {basis})", "", "## 인용 근거", ""]
    L += [f"- [{h.get('source')}] {letter.hit_tag(h)}: {(h.get('snippet') or '')[:300]}" for h in letter._quotes(v)]
    L += ["", "## 붙임 사본", ""] + [f"- {a['source']} → {a['saved'] or '찾지 못함'}" for a in atts]
    (folder / "review.md").write_text("\n".join(L) + "\n")
    return {"dir": str(folder), "opinion": str(folder / "opinion.txt"), "letters": [str(folder / "opinion_letter.md")],
            "docx": [str(docx)] if docx.exists() else [], "review": str(folder / "review.md"), "attachments": atts,
            "deadline": dl}


# ---------------------------------------------------------------- 반영 여부(네트워크 없음)


def _load_notices() -> dict[str, dict]:
    out = {}
    p = DATA / "notices.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            if line.strip():
                try:
                    j = json.loads(line)
                    out[f"{j.get('bidNtceNo')}-{j.get('bidNtceOrd')}"] = j
                except ValueError:
                    pass
    return out


def _detail(nid: str) -> dict:
    p = DATA / "detail" / f"{nid}.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def judge_reflection(case: dict, pre_text: str | None, bid_text: str | None, *, bid_deadline: str = "",
                     now: datetime | None = None) -> dict:
    """순수 함수. 반환 {verdict, close, diff}. 문자열 존부만으로 결론 내지 않는다(감사 19):
    자동 종결 없이 '반영 추정' / '미반영 추정' / '확인불가' 로 적고 사람이 cases close 로 종결한다."""
    from . import cases as C

    if bid_text is None or pre_text is None or len(C._norm(bid_text)) < C.MIN_TEXT:
        return {"verdict": "확인불가(본 공고 텍스트 없음·비어 있음)", "close": None, "diff": None}
    d = C.diff_summary(pre_text, bid_text, case.get("evidence") or [])
    if not case.get("evidence"):
        return {"verdict": "확인불가(대조 문구 없음)", "close": None, "diff": d}
    if d["status"] == "문구 삭제":
        other = C._requirement_hits(bid_text)
        return {"verdict": "의견 반영 추정 — 다른 상표·모델 지정이 있음(사람 확인)" if other
                else "의견 반영 추정(본 공고에서 문구 삭제 — 사람 확인)", "close": None, "diff": d}
    dl = C.parse_dt(bid_deadline)
    passed = bool(dl and (now or datetime.now()) > dl)
    if d["status"] == "문구 유지":
        return {"verdict": "미반영 추정(본 공고에 문구 유지)" + (" — 본 공고 마감 지남(사람 확인)" if passed else ""),
                "close": None, "diff": d}
    return {"verdict": "확인불가(사전규격에서 문구를 찾지 못함)", "close": None, "diff": d}


def verify(store, *, notices: dict | None = None, findings: dict | None = None, now: datetime | None = None) -> list[dict]:
    """사전규격 의견 사건마다 본 공고를 찾아 연결하고, 의견을 등록(송부)한 건은 반영 여부를 판정."""
    from . import cases as C

    notices = notices if notices is not None else _load_notices()
    out = []
    for c in store.list():
        if c.get("kind") != KIND or c["status"] in ("종결", "기각"):
            continue
        nid = c["nid"]
        bid = c.get("linked_nid") or ""
        how = "기존 연결"
        if not bid:
            bid, how = link_bid(nid, notices.get(nid) or {}, notices, _detail)
            if bid:
                store.set(nid, linked_nid=bid)
                store.note_event(nid, "본 공고 연결", actor="prespec", reason=f"{bid} ({how})")
        if not bid:
            out.append({"nid": nid, "verdict": "본 공고 아직 없음", "linked": ""})
            continue
        if c["status"] not in C.ACTIVE:
            out.append({"nid": nid, "verdict": f"본 공고 게시됨({bid}) — 의견 등록 전", "linked": bid})
            continue
        r = judge_reflection(c, C.local_text(nid), C.local_text(bid),
                             bid_deadline=str((_detail(bid).get("dmItemMap") or {}).get("slprRcptDdlnDt") or ""), now=now)
        store.add_check(nid, [{"order": bid, "kind": "본 공고"}], r["verdict"], r.get("diff"))
        if c["status"] == "송부":
            store.transition(nid, "확인중", actor="prespec", reason="본 공고 연결")
            c = store.get(nid)
        if r.get("close") and c["status"] == "확인중":
            store.transition(nid, "종결", actor="prespec", outcome=r["close"], reason=r["verdict"])
        out.append({"nid": nid, "linked": bid, **r})
    return out


def upcoming(store, today: date | None = None) -> list[dict]:
    """의견 등록 전(검토대기·승인) 사전규격 사건, 마감 임박순."""
    from . import cases as C

    today = today or date.today()
    rows = []
    for c in store.list(("검토대기", "승인")):
        if c.get("kind") != KIND:
            continue
        dl = C.parse_dt(c.get("opinion_deadline"))
        rows.append({"nid": c["nid"], "title": c["title"], "agency": c["agency"], "deadline": c.get("opinion_deadline") or "",
                     "days": (dl.date() - today).days if dl else None, "status": c["status"]})
    return sorted(rows, key=lambda r: (r["days"] is None, r["days"] if r["days"] is not None else 0))
