"""검토 우선순위(R-7): 사건마다 추천 / 검토 / 참고.

운영 형태: 매일 근거 붙은 추천 목록 → 사람이 승인 한 번 → 나머지(발송·수정 확인)는 자동.
무인 자동 발송(send.auto_policy 의 실제 경로)은 코드에 있으나 기본 꺼짐이고, 평가 근거상 권하지 않는다.

추천: 규칙 후보(A·T·S, 또는 공공 M — B·C·P 는 LLM 이 높음이어도 추천 아님) + 기관이 공식 목록·나라장터 소관구분으로 공공 확인(basis list/nara)
      + LLM 독립 판정 2회 이상 모두 "위반 가능성 높음"(인용 검증 통과, 정당 사유 없음) + 첨부 완전 + 마감 전
검토: 규칙 후보이나 위 조건 중 하나 이상이 빠짐(무엇이 빠졌는지 missing 에)
참고: 마감 지남, 공공기관 아님, LLM 이 위반 가능성 낮다고 봄, 지금은 후보가 아님 등
"""
from __future__ import annotations

from datetime import datetime

LEVELS = ("추천", "검토", "참고")
LETTER_GRADES = ("A", "T", "S")
SME_GRADES = ("M",)  # 지방중기청 신고용 공문 기본
PRESPEC_KIND = "사전규격 의견"
CONFIRMED = ("list", "nara")


def _dt(s):
    from .cases import parse_dt

    return parse_dt(s)


def compute(case: dict, finding: dict | None, now: datetime | None = None, model: str | None = None) -> dict:
    """반환 {level, missing: [...], why: [...], hours_left, deadline, deadline_kind, ok: [...]}
    model: 'v1' | 'v2' | None(설정·G2B_MODEL 을 따름)"""
    now = now or datetime.now()
    v = finding or {}
    pre = case.get("kind") == PRESPEC_KIND
    grade = v.get("grade") or "-"
    dl = case.get("opinion_deadline") if pre else case.get("deadline")
    d = _dt(dl)
    hours = round((d - now).total_seconds() / 3600, 1) if d else None
    out = {"level": "검토", "missing": [], "why": [], "ok": [], "hours_left": hours, "deadline": dl or "",
           "deadline_kind": "의견 마감" if pre else "입찰 마감"}
    refer = []
    # 등급(현재 탐지 결과 기준)
    if grade in LETTER_GRADES or (grade in SME_GRADES and not pre):
        out["ok"].append(f"규칙 {grade}" + (f"(신뢰도 {v.get('confidence')})" if v.get("confidence") else ""))
    elif not finding:
        refer.append("현재 탐지 결과에 없음")
    else:
        refer.append(f"지금은 후보 아님(현재 등급 {grade})")
    # 마감
    if hours is None:
        out["missing"].append(f"{out['deadline_kind']} 미상")
    elif hours < 0:
        refer.append(f"{out['deadline_kind']} 지남")
    else:
        out["ok"].append(f"{out['deadline_kind']}까지 {hours:.0f}시간")
    # 기관
    inst = v.get("institution") or {}
    if inst.get("public") is False:
        refer.append(f"공공기관 아님({inst.get('kind', '')})")
    elif inst.get("public") is True and inst.get("basis") in CONFIRMED:
        out["ok"].append(f"공공 확인({'공식 목록' if inst.get('basis') == 'list' else '나라장터 소관구분'})")
    elif inst.get("public") is True:
        out["missing"].append("공공 확인(지금은 기관명 추정)")
    else:
        out["missing"].append("기관 판정 없음")
    # 첨부를 일부만 받았거나 일부만 읽었으면 추천하지 않는다(빠진 쪽에 예외·동등 허용 조항이 있을 수 있음)
    if v.get("parse_partial"):
        out["missing"].append(f"첨부 일부만 읽음({len(v['parse_partial'])}건)")
    if v.get("attach_incomplete"):
        out["missing"].append("첨부 일부만 받음")
    # 수의계약(N-8): 카드에 표시하고, 소액(추정가격 2천만원 이하·미상)·1인 견적·수의시담은 추천하지 않는다.
    # 근거: 국가계약법 시행령 제30조제1항제2호·지방계약법 시행령 제30조제1항제2호(2천만원 이하는 1인 견적 가능 — 상대방을
    # 정해 사는 구조라 상표 지정이 경쟁 제한인지 불확실), 같은 조 제2항(2천만원 초과 소액수의는 전자조달 견적 경쟁).
    if not pre and _is_suui(v):
        su = v.get("suui") or {}
        price = float(v.get("price") or su.get("price") or 0)
        method = su.get("method") or (v.get("meta") or {}).get("cntrctCnclsMthdNm") or ""
        one = su.get("one") if su else False
        if not price or price <= 20_000_000 or one:
            out["missing"].append(f"수의계약 소액·1인 견적({method}, 추정가격 {int(price):,}원) — 상표 지정 적용 여부 사람 확인"
                                  if price else f"수의계약({method}), 추정가격 미상 — 상표 지정 적용 여부 사람 확인")
        else:
            out["ok"].append(f"수의계약({method}, 추정가격 {int(price):,}원 — 견적 경쟁)")
    # v2(G2B_MODEL=v2): 상표 지정 계열은 'LLM 2회 높음' 대신 구조화 추출 2회 + 결정 규칙이 모두 '위반'이어야 추천
    if _use_v2(v, model):
        _v2_conditions(v, out, refer)
        return _finish(out, refer, pre, grade)
    # LLM: 독립 판정 2회 이상이 모두 '위반 가능성 높음'이어야 추천
    llm = v.get("llm") or {}
    if not llm:
        out["missing"].append("LLM 판정")
    elif llm.get("ok") is not True and llm.get("agree") is not False:
        out["missing"].append(f"LLM 판정 무효({llm.get('reason', '검증 실패')})")
    elif llm.get("agree") is False:
        out["missing"].append("LLM 판정 엇갈림(2회 판정이 서로 다름)")
    elif llm.get("verdict") == "위반 가능성 높음":
        if llm_agrees_high(llm):
            out["ok"].append(f"LLM 위반 가능성 높음({llm.get('n_votes')}회 일치)")
        elif llm.get("legit_reasons"):
            out["missing"].append("LLM 이 정당 사유를 함께 제시: " + ", ".join(map(str, llm["legit_reasons"]))[:80])
        else:
            out["missing"].append("LLM 높음이 1회뿐(2회 일치 필요)")
    elif llm.get("verdict") == "위반 가능성 낮음":
        refer.append("LLM 위반 가능성 낮음" + (f" — {', '.join(map(str, llm.get('legit_reasons') or []))}" if llm.get("legit_reasons") else ""))
    else:
        out["missing"].append(f"LLM '{llm.get('verdict') or '판단 불가'}'")
    return _finish(out, refer, pre, grade)


def _finish(out: dict, refer: list, pre: bool, grade: str) -> dict:
    if refer:
        out["level"], out["why"] = "참고", refer
    elif out["missing"]:
        out["level"], out["why"] = "검토", [f"빠짐: {m}" for m in out["missing"]]
    else:
        out["level"], out["why"] = "추천", out["ok"]
    out["letter"] = "opinion" if pre else ("sme" if grade in SME_GRADES else "agency")
    return out


def _use_v2(v: dict, model: str | None = None) -> bool:
    """v2 모델이 켜져 있고 상표 지정 계열(M 아님)이면 v2 조건을 쓴다."""
    if (v.get("grade") or "-") in SME_GRADES:
        return False
    if model:
        return model == "v2"
    try:
        from .v2 import active

        return active()
    except ImportError:
        return False


def _v2_conditions(v: dict, out: dict, refer: list) -> None:
    r = v.get("v2") or {}
    fin = r.get("final") or {}
    if not r or r.get("evidence_hash") not in (None, v.get("evidence_hash")):
        out["missing"].append("v2 판정 없음(또는 원문이 바뀜)")
        return
    if r.get("stage") == "실패":
        out["missing"].append(f"v2 판정 실패({r.get('error', '')[:60]})")
    elif fin.get("level") == "위반" and fin.get("agree"):
        out["ok"].append("v2 추출 2회 일치 위반: " + "; ".join(fin.get("reasons") or [])[:120])
        if (v.get("grade_rule") or v.get("grade")) == "B":
            out["missing"].append("규칙 교차 확인: 규칙은 동등 이상·호환 문맥(B)으로 봄")
    elif fin.get("level") == "경계" or fin.get("level") == "위반":
        out["missing"].append("v2 경계: " + "; ".join(fin.get("reasons") or ["두 추출의 결론이 다름"])[:160])
    else:
        refer.append("v2 해당 없음" + (f" — {'; '.join(fin.get('reasons') or [])[:120]}" if fin.get("reasons") else ""))


def _is_suui(v: dict) -> bool:
    return bool(v.get("suui")) or "수의" in str((v.get("meta") or {}).get("cntrctCnclsMthdNm") or "")


def llm_agrees_high(llm: dict | None) -> bool:
    """2회 이상 독립 판정이 모두 '위반 가능성 높음'(llm_judge.auto_send_ok 가 있으면 그것)."""
    if not llm:
        return False
    try:
        from .llm_judge import auto_send_ok

        return bool(auto_send_ok(llm))
    except ImportError:
        return bool(llm.get("ok") and llm.get("verdict") == "위반 가능성 높음" and llm.get("agree") is True
                    and (llm.get("n_votes") or 0) >= 2 and not llm.get("legit_reasons"))


def sort_key(p: dict) -> tuple:
    """우선순위 → 마감 임박(남은 시간 적은 순, 미상은 뒤)."""
    h = p.get("hours_left")
    return (LEVELS.index(p["level"]) if p["level"] in LEVELS else 9, h is None, h if h is not None else 0)


def rank(store, findings: dict, statuses=("검토대기", "승인"), now: datetime | None = None) -> list[dict]:
    """사건 + 우선순위, 정렬됨. 각 항목: {case, finding, p}"""
    rows = []
    for c in store.list(statuses):
        v = findings.get(c["nid"])
        rows.append({"case": c, "finding": v, "p": compute(c, v, now)})
    rows.sort(key=lambda r: (r["case"].get("kind") != PRESPEC_KIND or r["p"]["level"] != "추천",) + sort_key(r["p"]))
    return rows


def today_list(ranked: list[dict]) -> list[dict]:
    """'오늘 볼 것': 추천 전부(사전규격 의견 마감 임박이 맨 위)."""
    return [r for r in ranked if r["p"]["level"] == "추천"]


def save(store, ranked: list[dict]):
    """사건 대장에 우선순위를 남긴다(목록·보고서용)."""
    for r in ranked:
        p = r["p"]
        store.set(r["case"]["nid"], priority=p["level"], priority_why="; ".join(p["why"])[:500])


def fmt_hours(h) -> str:
    if h is None:
        return "마감 미상"
    if h < 0:
        return "마감 지남"
    if h < 48:
        return f"{h:.0f}시간 남음"
    return f"{h / 24:.0f}일 남음"


def card(r: dict, cfg=None) -> dict:
    """사람이 볼 카드 한 장(일일 요약 md·HTML·요약 메일·review 공용)."""
    from . import letter

    c, v, p = r["case"], r["finding"] or {}, r["p"]
    nid = c["nid"]
    q = {}
    try:
        hits = [h for h in (v.get("hits") or []) if h.get("role", "requirement") == "requirement"] or (v.get("hits") or [])
        qs = letter._quotes({**v, "hits": hits}) if hits else []
        if qs:
            q = {"source": qs[0].get("source", ""), "tag": letter.hit_tag(qs[0]), "text": (qs[0].get("snippet") or "")[:220]}
    except Exception:  # noqa: BLE001
        q = {}
    llm = v.get("llm") or {}
    llm_txt = ""
    if llm:
        llm_txt = f"{llm.get('verdict') or '-'}"
        if llm.get("agree") is False:
            llm_txt = "판정 엇갈림(2회 판정이 서로 다름)"
        elif llm.get("n_votes"):
            llm_txt += f" · {llm['n_votes']}회" + (" 일치" if llm.get("agree") else "")
        if not llm.get("ok") and llm.get("agree") is not False:
            llm_txt += " (판정 버림)"
        if llm.get("reasoning"):
            llm_txt += f" — {str(llm['reasoning'])[:200]}"
    pre = c.get("kind") == PRESPEC_KIND
    folder = f"data/letters/{nid}"
    draft = f"{folder}/opinion.txt" if pre else f"{folder}/letter_{p.get('letter', 'agency')}.md"
    auto_addr = False
    if cfg is not None and not pre:
        try:
            from .send import recipient_info

            auto_addr = bool(recipient_info(nid, v, cfg).get("auto_ok"))
        except Exception:  # noqa: BLE001
            auto_addr = False
    if pre:
        cmd = f"opinion.txt 를 나라장터 의견란에 붙여 넣은 뒤: python -m g2b cases sent {nid} --via \"나라장터 사전규격 의견\""
    else:
        cmd = f"python -m g2b review --approve {nid}" + (" --send" if auto_addr else "")
    return {"nid": nid, "title": c.get("title") or "", "agency": c.get("agency") or "", "grade": v.get("grade") or c.get("grade"),
            "level": p["level"], "why": p["why"], "ok": p["ok"], "missing": p["missing"], "hours": p["hours_left"],
            "deadline": p["deadline"], "deadline_kind": p["deadline_kind"], "time_left": fmt_hours(p["hours_left"]),
            "quote": q, "llm": llm_txt, "draft": draft, "cmd": cmd, "kind": c.get("kind") or "공문",
            "confidence": v.get("confidence"), "counter": v.get("counter_signals") or [], "auto_addr": auto_addr,
            "status": c["status"]}
