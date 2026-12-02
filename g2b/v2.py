"""v2 탐지 모델 실행: 대상 → 1차 넓은 추출(작은 모델) → 2차 확인 추출 2회(큰 모델) → 결정 규칙.

  active()                          → v2 를 쓰는가(G2B_MODEL 또는 config [run] model, 기본 v1)
  run(nid, finding, docs)           → v2 결과 dict(findings[nid]['v2'] 에 넣는 모양)
  apply_to_finding(finding, result) → finding 에 v2 결과를 반영(규칙 등급이 없으면 v2 등급으로 올리고 인용 근거를 hits 에 보탠다)

M(계약방법)은 v2 가 보지 않는다 — v1 LLM 판정(llm_judge) 그대로.
"""
from __future__ import annotations

import os
import time

from . import decide, extractor

RULE_LETTER = ("A", "T", "S")


def active(cfg=None) -> bool:
    env = os.environ.get("G2B_MODEL", "").strip().lower()
    if env:
        return env == "v2"
    try:
        if cfg is None:
            from . import config

            cfg = config.load()
        return str(getattr(cfg.run, "model", "v1")).lower() == "v2"
    except Exception:  # noqa: BLE001 — 설정을 못 읽으면 기본(v1)
        return False


def _summ(ext: dict | None) -> dict:
    if not ext:
        return {}
    return {k: ext.get(k) for k in ("ok", "error", "tier", "variant", "model", "seconds", "cached", "cost_usd", "exemplars",
                                    "excerpt_chars", "item_list_table", "qualification", "contract")} | {
        "items": ext.get("items"), "n_m_cands": len(ext.get("m_cands") or []), "n_e_cands": len(ext.get("e_cands") or []),
        "equivalence": [{k: e.get(k) for k in ("scope", "applies_to_item", "quote", "file", "verified")} for e in ext.get("equivalence") or []][:12],
        "justifications": ext.get("justifications"), "dropped": len(ext.get("dropped") or [])}


def _dsumm(d: dict) -> dict:
    keep = ("item", "brand", "model", "file", "quote", "role", "mandate", "nature", "status", "why", "mandate_quote")
    return {"level": d["level"], "grade": d["grade"], "violating": d["violating"], "reasons": d["reasons"][:12],
            "mentions": [{k: m.get(k) for k in keep} for m in d["mentions"] if m.get("role") == "요구 규격"][:12]}


def run(nid: str, finding: dict, docs: list[tuple[str, str]], *, include_private: bool | None = None,
        exclude_splits: set[str] | None = None, cap: int | None = None, use_cache: bool = True) -> dict:
    """반환: {eligible, why, stage('대상 아님'|'1차 탈락'|'2차'|'실패'), wide, confirm:[…], final:{level, grade, agree, …},
    calls, seconds}. 호출 실패·상한이면 stage='실패'(error)."""
    t0 = time.time()
    ok, why = extractor.eligible(finding, docs, include_private)
    out = {"version": extractor.VERSION, "eligible": ok, "why": why, "stage": "대상 아님", "wide": None, "confirm": [],
           "final": {"level": "해당 없음", "grade": None, "agree": None, "reasons": [why] if why else []}, "calls": 0, "new_calls": 0}
    if not ok:
        return out
    kw = dict(exclude_splits=exclude_splits, cap=cap, use_cache=use_cache)
    if finding.get("grade") not in RULE_LETTER:
        w = extractor.extract(nid, finding, docs, tier="wide", **kw)
        out["calls"] += 1
        if not w or not w.get("ok"):
            out.update(stage="실패", error=(w or {}).get("error", "백엔드 없음"), capped=bool((w or {}).get("capped")))
            return out
        out["new_calls"] += 0 if w.get("cached") else 1
        dw = decide.decide(w, finding, docs, lenient=True)
        out["wide"] = {**_summ(w), "decision": _dsumm(dw)}
        if dw["level"] != "위반":
            out["stage"] = "1차 탈락"
            out["final"]["reasons"] = ["1차 추출: 사는 품목에 걸린 요구 규격 상표·모델 언급 없음"] + dw["reasons"][:4]
            out["seconds"] = round(time.time() - t0, 1)
            return out
    out["stage"] = "2차"
    decs = []
    for v in (0, 1):
        c = extractor.extract(nid, finding, docs, tier="confirm", variant=v, **kw)
        out["calls"] += 1
        if not c or not c.get("ok"):
            out.update(stage="실패", error=(c or {}).get("error", "백엔드 없음"), capped=bool((c or {}).get("capped")))
            return out
        out["new_calls"] += 0 if c.get("cached") else 1
        d = decide.decide(c, finding, docs)
        decs.append(d)
        out["confirm"].append({**_summ(c), "decision": _dsumm(d)})
    fin = decide.combine(decs)
    reasons = []
    for d in decs:
        reasons += [r for r in d["reasons"] if r not in reasons]
    out["final"] = {**fin, "reasons": reasons[:10],
                    "quotes": [{"file": m.get("file"), "text": m.get("quote"), "brand": m.get("brand"), "model": m.get("model"),
                                "mandate_quote": m.get("mandate_quote") if m.get("mandate") else ""}
                               for m in decs[0]["mentions"] if m["status"] == "위반"][:4]}
    out["seconds"] = round(time.time() - t0, 1)
    return out


def apply_to_finding(finding: dict, result: dict) -> dict:
    """findings 항목에 v2 결과를 붙인다. 규칙 등급이 '-'·C·B·P 인데 v2 가 위반이면 v2 등급으로 올리고(v2_promoted),
    공문 인용(letter 는 hits 를 쓴다)을 위해 v2 위반 언급을 요구 규격 hit 로 보탠다."""
    f = dict(finding)
    f["v2"] = result
    fin = result.get("final") or {}
    if fin.get("level") == "위반" and f.get("grade") not in RULE_LETTER + ("M",):
        f["grade_rule"] = f.get("grade")
        f["grade"] = fin.get("grade") or "S"
        f["v2_promoted"] = True
        f["confidence"], f["confidence_score"] = "low", 0.3
        f["reasons"] = (f.get("reasons") or []) + ["v2 추출 2회 일치: " + "; ".join(fin.get("reasons") or [])[:300]]
        f["counter_signals"] = (f.get("counter_signals") or []) + [f"규칙 등급 {f['grade_rule']} — v2 추출로 올린 후보(사람 확인 필수)"]
        hits = list(f.get("hits") or [])
        for q in fin.get("quotes") or []:
            hits.append({"brand": q.get("brand") or "(모델단독)", "matched": q.get("brand") or q.get("model") or "",
                         "models": [q["model"]] if q.get("model") else [], "equiv": False, "compat": False,
                         "snippet": q.get("text") or "", "source": q.get("file") or "", "mandate": bool(q.get("mandate_quote")),
                         "local_equiv": False, "model_only": not q.get("brand"), "role": "requirement",
                         "role_why": "v2 추출(요구 규격)", "doc_type": "", "product": ""})
        f["hits"] = hits
    return f
