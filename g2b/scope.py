"""현재 운영 범위: 직접생산 요구와 규격의 충돌, 경쟁제품의 확인 요구 누락 의심.

등급·LLM 결론만으로 범위를 넓히지 않는다. 일반 상표 지정, 제조물품 등록,
직접생산 위반 시 제재를 설명한 공통 조항은 직접생산 참가자격 근거가 아니다.
"""
from __future__ import annotations

import re

NAME = "직접생산 관련"
OUTSIDE = "직접생산 관련 근거 없음 — 현재 탐지 범위 밖"
CERT = re.compile(r"직접\s*생산\s*(?:확인\s*(?:증명서|서)?|증명서)")
REQUIRE = re.compile(r"소지|보유|제출|필수|요구|발급\s*받|갖추|유효|참가\s*자격|확인된\s*(?:자|업체)")
BOILERPLATE = re.compile(r"확인\s*기준.{0,35}위반|확인.{0,20}취소|확인.{0,20}제재")
NEGATED = re.compile(r"해당\s*없|요구하지|제출하지|제출\s*불필요|불요|적용하지|대상\s*아님|대상이\s*아닌")
SOURCE = re.compile(r"^\[(.+?\.(?:hwpx?|pdf|xlsx?|docx?|txt|zip|pptx?|hml))\]\s+(.*)$", re.S | re.I)


def direct_quotes(v: dict | None) -> list[tuple[str, str]]:
    out = []
    for raw in (v or {}).get("direct_prod") or []:
        # 파일명 자체가 [국가-제한경쟁] 등을 포함할 수 있다.
        match = SOURCE.match(str(raw))
        if match:
            source, quote = match.groups()
        else:
            source, sep, quote = str(raw).removeprefix("[").partition("] ")
            if not sep:
                source, quote = "공고문", str(raw)
        text = " ".join(quote.split())
        match = CERT.search(text)
        if not match or source.startswith(("사전규격/", "발주계획/")):
            continue
        tail = text[match.start():match.end() + 180]
        if BOILERPLATE.search(tail) or NEGATED.search(tail):
            continue
        if REQUIRE.search(tail):
            out.append((source, quote))
    return list(dict.fromkeys(out))


def assess(v: dict | None) -> dict:
    v = v or {}
    evidence = direct_quotes(v)
    if evidence:
        return {"included": True, "kind": "requirement_conflict", "reason": "직접생산 확인 참가자격 근거 있음", "quotes": evidence}
    if v.get("grade") == "M" and v.get("competition_items") and not v.get("m_excluded"):
        return {"included": True, "kind": "missing_requirement", "reason": "경쟁제품의 직접생산 확인 요구 누락 의심", "quotes": []}
    return {"included": False, "kind": "", "reason": OUTSIDE, "quotes": []}


def included(v: dict | None) -> bool:
    return assess(v)["included"]


def require(v: dict | None) -> None:
    if not included(v):
        raise ValueError(OUTSIDE)


def apply(v: dict) -> dict:
    """분석용 원래 등급은 보존하되 운영 탐지 결과는 직접생산 관련 건만 남긴다."""
    result = assess(v)
    v["detection_scope"] = result
    if not result["included"] and v.get("grade") not in (None, "-"):
        v["grade_outside_scope"] = v["grade"]
        v["grade"] = "-"
    return v


def reconcile(store, findings: dict) -> dict:
    """기존 사건·공문은 이력으로 보존하고 범위 밖 건을 운영 목록에서 제외한다."""
    excluded, restored = [], []
    for c in store.list(include_excluded=True):
        result = assess(findings.get(c["nid"]))
        # 송부 당시 직접생산 사건이었다면 정정으로 요구 문구가 사라져도 계속 추적한다.
        frozen = c.get("scope_kind") and c["status"] in ("송부", "확인중", "종결")
        reason = "" if result["included"] or frozen else OUTSIDE
        if result["included"] and not frozen:
            store.set(c["nid"], scope_kind=result["kind"])
        if (c.get("scope_excluded") or "") == reason:
            continue
        store.set(c["nid"], scope_excluded=reason)
        store.note_event(c["nid"], "탐지 범위 제외" if reason else "탐지 범위 복원", actor="scope",
                         reason=reason or "직접생산 관련 근거 확인")
        (excluded if reason else restored).append(c["nid"])
    return {"excluded": excluded, "restored": restored}
