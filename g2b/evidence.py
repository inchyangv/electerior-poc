"""탐지·공문·시정 대조에서 함께 쓰는 출처가 있는 원문 근거."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

VERSION = 3


def norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def quote_hit(source: str, text: str, *, brand="", model="", origin="llm") -> dict:
    return {"source": source, "snippet": text, "brand": brand, "matched": brand or model,
            "models": [model] if model and norm(model) in norm(text) else [],
            "mandate": False, "equiv": False, "compat": False, "role": "requirement",
            "origin": origin, "model_only": bool(model and not brand)}


def quotes(finding: dict, limit: int = 4) -> list[dict]:
    """규칙 근거와 검증된 AI 인용을 합친다. 선별기의 미검증 요약은 인용하지 않는다."""
    hits = [h for h in finding.get("hits") or [] if h.get("role", "requirement") == "requirement"]
    sc = finding.get("screen") or {}
    if sc.get("quote_verified") is True and sc.get("file") and sc.get("quote"):
        hits.append(quote_hit(sc["file"], sc["quote"], brand=sc.get("brand") or "",
                              model=sc.get("model") or "", origin="screen"))
    llm = finding.get("llm") or {}
    current = not llm.get("evidence_hash") or llm["evidence_hash"] == finding.get("evidence_hash")
    if llm.get("ok") is True and current and llm.get("verdict") == "위반 가능성 높음":
        for q in llm.get("quotes") or []:
            if q.get("verified") and q.get("file") and q.get("text"):
                hits.append(quote_hit(q["file"], q["text"]))
    # 본공고 규격의 지정 문구를 먼저 보여 준다. 같은 파일의 서로 다른 근거는 보존한다.
    hits.sort(key=lambda h: (h.get("origin") == "llm",
                             bool(re.match(r"사전규격|발주계획|00_공고상세|공고명", h.get("source") or "")),
                             not h.get("mandate"), not h.get("models"), h.get("equiv", False)))
    out, seen = [], set()
    for h in hits:
        key = (h.get("source"), norm(h.get("snippet") or ""))
        if not all(key) or key in seen:
            continue
        seen.add(key)
        out.append(h)
        if len(out) >= limit:
            break
    return out


def keys(finding: dict) -> list[str]:
    out = []
    # 오래된 대장에 출처·발췌 없이 모델만 있는 규칙 근거도 대조 키는 보존한다.
    rule = [h for h in finding.get("hits") or [] if h.get("role", "requirement") == "requirement"
            and (h.get("models") or h.get("mandate"))]
    all_quotes = quotes(finding, limit=8)
    designated = [h for h in all_quotes if h.get("origin") == "screen"]
    for h in rule or designated or all_quotes:
        candidates = [m for m in (h.get("models") or [])[:2] if len(norm(m)) >= 5]
        if not candidates:
            # P3·Leo 같은 짧은 모델은 단독 대조하면 잡음이 많다. 상표와 함께 또는 원문 문장으로 대조한다.
            candidates = [h.get("snippet") or ""]
        for text in candidates:
            key = norm(text)
            if len(key) >= 5 and key not in out:
                out.append(key)
    return out[:8]


def fingerprint(finding: dict, settings: dict | None = None) -> str:
    """초안 재생성이 필요한 변경만 감지한다(LLM 호출 시간·캐시 여부 제외)."""
    data = {k: finding.get(k) for k in ("grade", "meta", "evidence_hash", "direct_prod", "mfg_only",
                                       "competition_items", "policy_signals", "institution", "screen", "parse_errors",
                                       "parse_partial", "attach_incomplete", "confidence", "counter_signals")}
    data["judgment"] = {k: (finding.get("llm") or {}).get(k) for k in
                        ("ok", "verdict", "agree", "n_votes", "reason", "reasoning", "legit_reasons")}
    data.update(version=VERSION, quotes=quotes(finding), keys=keys(finding), settings=settings)
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validate_ai(finding: dict, docs: list[tuple[str, str]]) -> dict:
    """공문 저장 직전 실제 원문에 AI 인용이 남아 있는지 다시 검사한다(네트워크 호출 없음)."""
    from .llm_judge import verify_quotes

    def primary(q):
        # 같은 인용이 본공고에도 있으면 본공고 원본을 붙인다.
        if re.match(r"사전규격|발주계획", q["file"]):
            for name, text in docs:
                if not re.match(r"사전규격|발주계획|00_공고상세|공고명", name) and norm(q["text"]) in norm(text):
                    return {**q, "file": name, "verified": "본공고 원문 일치"}
        return q

    v = dict(finding)
    sc = finding.get("screen") or {}
    if sc:
        good, _ = verify_quotes([{"file": sc.get("file", ""), "text": sc.get("quote", "")}], docs)
        v["screen"] = {**sc, "quote_verified": bool(good)}
        if good:
            v["screen"]["file"] = primary(good[0])["file"]
    llm = finding.get("llm") or {}
    if llm:
        good, bad = verify_quotes(llm.get("quotes") or [], docs)
        v["llm"] = {**llm, "quotes": [primary(q) for q in good]}
        if bad:
            v["llm"].update(ok=False, reason=f"원문 재검증 실패({len(bad)}개 인용)")
    # 구조화 추출에서 추가한 hit 도 원문을 확인한다.
    hits = []
    for h in finding.get("hits") or []:
        if h.get("role_why") == "v2 추출(요구 규격)":
            good, _ = verify_quotes([{"file": h.get("source", ""), "text": h.get("snippet", "")}], docs)
            if not good:
                continue
            h = {**h, "source": good[0]["file"]}
        hits.append(h)
    v["hits"] = hits
    return v
