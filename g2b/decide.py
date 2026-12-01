"""v2 결정 규칙: 구조화 추출(extractor) → 결론. 같은 추출이면 늘 같은 결론이고, 언급마다 사유가 남는다.

  decide(ext, finding, docs, lenient=False) → {level, grade, mentions:[{…, status, why}], reasons}
      level: '위반' | '경계' | '해당 없음'
      lenient=True: 1차(넓은 선별)용 — 동등 이상·정당 사유는 보지 않고 '검증된 요구 규격 언급이 사는 품목에 있는가'만 본다.
  combine(decisions) → 2차 독립 추출 2회의 결론을 합친다(둘 다 '위반'이고 위반 상표가 겹칠 때만 '위반', agree)

규칙(언급 하나에 대해, 위에서부터 처음 걸리는 것):
  1. 역할이 요구 규격이 아님 → 해당 없음(역할)
  2. 다품목 단가 품목표(추출 또는 공고명) → 해당 없음
  3. 품목 성격이 소프트웨어·소모품·부품·의약·용역 → 해당 없음
  4. 같은 품목(또는 품목 미지정)에 정당 사유(호환·특허·우수조달·유지보수 대상) → 해당 없음 / 설치지침 인용 → 경계
  5. 그 품목에 직접 걸린 동등 이상 → 해당 없음(강제 표현·동등품 불인정이 있으면 경계)
  6. 규칙(정규식) 교차 확인: 같은 상표를 규칙이 구성품·대상 설비·발주기관 상호 등으로만 봄 → 경계
  7. 미검증 반대 인용(동등·정당 사유) 또는 같은 파일의 코드 동등 후보를 추출이 분류하지 않음 → 경계
  8. 문서 전체 일반 조항만 있음 → 강제 표현·닫힌 목록이면 위반(경고), 아니면 경계
  9. 나머지 → 위반
공고: 위반 언급 1개 이상 → 위반, 경계만 → 경계, 없음 → 해당 없음.
등급: 강제·닫힌 목록·동등품 불인정 → T, 직접생산·제조 제한 → A, 그 밖 → S. 게시된 수의계약 정당 사유가 있으면 해당 없음.
"""
from __future__ import annotations

import re

from . import detect

EXCLUDED_NATURE = {"소프트웨어·라이선스", "소모품", "부품·교체부품", "의약·시약·식자재", "용역·유지보수"}
HARD_JUST = {"기존 설비 호환·증설", "특허·독점·생산자 1인", "우수조달·혁신·성능인증", "유지보수·수리 대상 장비"}
NONREQ_RULE_ROLES = {"component_maker", "maker_list", "subcomponent", "issuer", "price_source", "target_equipment", "reference_doc"}
LEVELS = ("위반", "경계", "해당 없음")


def _n(s: str) -> str:
    return re.sub(r"[\s()（）\[\]·,./_-]", "", str(s or "")).lower()


def _same_item(a: str, b: str) -> bool:
    a, b = _n(a), _n(b)
    return bool(a and b and (a == b or a in b or b in a))


def _item_nature(items: list[dict], name: str) -> str:
    for it in items:
        if _same_item(it.get("name", ""), name):
            return it.get("nature", "")
    return "" if len(items) != 1 else items[0].get("nature", "")  # 품목이 하나면 그 품목


def _rule_roles(finding: dict, brand: str, model: str) -> set[str]:
    out = set()
    for h in finding.get("hits") or []:
        hb = str(h.get("brand", "") if isinstance(h, dict) else getattr(h, "brand", ""))
        hm = h.get("matched", "") if isinstance(h, dict) else getattr(h, "matched", "")
        if (_n(brand) and (_n(brand) in _n(hb) or _n(hb) in _n(brand) or _n(hm) == _n(brand))) or \
                (_n(model) and any(_n(model) == _n(x) for x in (h.get("models") or []))):
            out.add(h.get("role") or "requirement")
    return out


def _hard(j: dict) -> bool:
    """정당 사유가 그것만으로 지정을 정당화하는가. 추출이 붙인 유형을 그대로 믿지 않는다(개발 표본: 기능 특허 번호 표기,
    새로 사는 설비 사이의 연동 요구를 '특허'·'기존 설비 호환'으로 붙인 사례). 기존 설비 호환은 문장에 이미 설치·운영 중인
    설비가 있어야 하고, 특허·독점·생산자 1인과 설치지침 인용은 경계 사유(강제 표현이 있으면 위반에 주의로)로만 쓴다."""
    t = j.get("type")
    if t == "기존 설비 호환·증설":
        return bool(re.search(r"기존|기\s*설치|설치되어|설치된|운영\s*중|사용\s*중|보유|증설|확장", j.get("quote", "")))
    return t in ("우수조달·혁신·성능인증", "유지보수·수리 대상 장비")


def decide(ext: dict, finding: dict | None = None, docs: list | None = None, lenient: bool = False) -> dict:
    finding = finding or {}
    items = ext.get("items") or []
    title = (finding.get("meta") or {}).get("bidNtceNm") or ""
    item_list = ext.get("item_list_table") or bool(detect.item_list_purchase(title))
    su = detect.suui_info(finding.get("meta"), docs or [], finding.get("price")) if docs is not None else None
    eqs, justs = ext.get("equivalence") or [], ext.get("justifications") or []
    classified = {e.get("cand_id") for e in eqs if e.get("cand_id")}
    unclassified_files = {c["file"] for c in (ext.get("e_cands") or []) if c["id"] not in classified}
    qual = ext.get("qualification") or {}
    res = []
    for m in ext.get("mentions") or []:
        item = m.get("item", "")
        if len(items) == 1 and not any(_same_item(it.get("name", ""), item) for it in items):
            item = items[0].get("name", "")  # 품목이 하나뿐이면 세트 구성 언급도 그 품목에 건다(동등 이상 적용 범위 판단용)
        nature = _item_nature(items, item)
        closed = bool(m.get("closed_list")) and bool(detect.CLOSED_LIST.search(m.get("quote", "")) or detect.MANDATE.search(m.get("quote", "")))
        mandate = bool(m.get("mandate_verified") or closed)
        st, why = "위반", []
        if m.get("role") != "요구 규격":
            st, why = "해당 없음", [f"역할: {m.get('role')}"]
        elif not m.get("verified"):
            st, why = "해당 없음", ["인용 미검증"]
        elif item_list:
            st, why = "해당 없음", ["다품목 단가 품목표"]
        elif nature in EXCLUDED_NATURE:
            st, why = "해당 없음", [f"품목 성격: {nature}"]
        elif su and su.get("legit"):
            st, why = "해당 없음", [f"수의계약 정당 사유 게시: {su['legit']}"]
        elif not lenient:
            mine = lambda x: not (x.get("item") or x.get("applies_to_item")) or _same_item(x.get("item") or x.get("applies_to_item"), item)  # noqa: E731
            hard = [j for j in justs if _hard(j) and mine(j)]
            soft = [j for j in justs if not _hard(j) and mine(j)]
            direct = [e for e in eqs if e.get("scope") == "이 품목에 직접" and mine(e)]
            general = [e for e in eqs if e.get("scope") == "문서 전체 일반 조항"]
            negated = [e for e in eqs if e.get("scope") == "동등품 불인정" and e.get("verified")]
            mandate = mandate or bool(negated)
            rr = _rule_roles(finding, m.get("brand", ""), m.get("model", ""))
            if hard:
                st = "해당 없음" if all(j.get("verified") for j in hard) else "경계"
                why = [f"정당 사유: {hard[0]['type']}" + ("" if hard[0].get("verified") else "(인용 미검증)")]
            elif direct and not mandate:
                st, why = ("해당 없음" if any(e.get("verified") for e in direct) else "경계"), ["이 품목에 동등 이상: " + direct[0].get("quote", "")[:60]]
            elif direct:
                st, why = "경계", ["강제 표현과 이 품목 동등 이상이 함께 있음"]
            elif soft and not mandate:
                st, why = "경계", [f"정당 사유 가능: {soft[0]['type']}"]
            elif rr and rr <= NONREQ_RULE_ROLES:
                st, why = "경계", [f"규칙 교차 확인: 규칙은 이 상표를 {'/'.join(sorted(rr))} 로 봄"]
            elif any(not e.get("verified") and e.get("scope") in ("이 품목에 직접", "문서 전체 일반 조항") for e in eqs):
                st, why = "경계", ["동등 이상 인용 미검증"]
            elif m.get("file") in unclassified_files:
                st, why = "경계", ["같은 문서의 동등·대체 문구 후보를 추출이 분류하지 않음"]
            elif general and not mandate:
                st, why = "경계", ["문서 전체 동등 이상 일반 조항 있음(이 품목에 직접 걸리지 않음)"]
            else:
                why = ((["강제 표현"] if mandate else ["단일 지정(동등 이상 없음)"]) + (["주의: 문서 전체 일반 조항 있음"] if general else [])
                       + ([f"주의: {soft[0]['type']} 문맥"] if soft else []))
        if st == "위반" and not (nature and item):
            st, why = "경계", why + ["구매 품목과의 연결이 불명확(품목·성격 미상)"]  # codex 검토 1: 연결 근거 필수
        res.append({**m, "nature": nature, "mandate": mandate, "status": st, "why": why})
    viol = [r for r in res if r["status"] == "위반"]
    border = [r for r in res if r["status"] == "경계"]
    level = "위반" if viol else "경계" if border else "해당 없음"
    grade = None
    if viol:
        if any(r["mandate"] for r in viol):
            grade = "T"
        elif qual.get("direct_production") or qual.get("manufacturer_only") or finding.get("direct_prod") or finding.get("mfg_only"):
            grade = "A"
        else:
            grade = "S"
    reasons = [f"{r['status']}: [{r.get('file')}] {r.get('brand')} {r.get('model')} — {'; '.join(r['why'])}" for r in res
               if r.get("role") == "요구 규격"]
    return {"level": level, "grade": grade, "lenient": lenient, "mentions": res, "reasons": reasons,
            "violating": sorted({k for r in viol for k in _keys(r)})}


PLACEHOLDER = {"", "미기재", "없음", "na", "n/a", "미상", "모름", "-", "모델단독"}


def _keys(m: dict) -> set[str]:
    """위반 언급의 식별 키(상표·모델 각각). 두 추출이 같은 언급을 짚었는지 비교할 때 하나라도 겹치면 같은 것으로 본다."""
    out = set()
    for x in (m.get("brand"), m.get("model")):
        for part in [x] + re.split(r"\s*(?:,|/|또는|및)\s*", str(x or "")):
            k = _n(part)
            if k not in PLACEHOLDER and len(k) >= 2:
                out.add(k)
    return out


def combine(decs: list[dict]) -> dict:
    """2차 독립 추출 결론 합치기. 모두 위반 + 위반 상표가 겹침 → 위반(agree). 하나라도 위반·경계 → 경계. 모두 해당 없음 → 해당 없음."""
    levels = [d["level"] for d in decs]
    agree = len(set(levels)) == 1
    common = set(decs[0]["violating"]) if decs else set()
    for d in decs[1:]:
        common &= set(d["violating"])
    if decs and all(lv == "위반" for lv in levels) and common:
        level = "위반"
    elif any(lv in ("위반", "경계") for lv in levels):
        level = "경계"
        agree = agree and levels[0] == "경계"
    else:
        level = "해당 없음"
    grades = [d["grade"] for d in decs if d.get("grade")]
    grade = None
    if level == "위반":
        grade = "T" if all(g == "T" for g in grades) else "A" if all(g in ("A", "T") for g in grades) else "S"
    return {"level": level, "grade": grade, "agree": agree, "levels": levels, "violating": sorted(common)}
