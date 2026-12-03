"""추천 판정 기준(정책): g2b/policy.toml 을 읽어 사건마다 어떤 기준이 적용되는지 정한다.

원칙: 추천은 "사람이 원문을 보고 바로 고개를 끄덕일 건"만. 판단이 갈리는 유형은 버리지 않고 '검토'로 보내며 왜 검토인지
한 줄로 적는다. 기준과 조문은 docs/판정기준.md.

  signals(finding, docs)  → 원문에서 코드로 뽑은 신호(수의계약 유형, 품목 범주, 강제+동등 병존, 선정 절차 언급,
                            사전규격 전용 근거, 설치 지침 문맥, 기존 설비 문장, 보조사업 대행)
  evaluate(finding)       → {"applied": [{no, name, effect, why}], "cap": "참고"|"검토"|None, "marks": [...], ...}
  apply_all(findings)     → 일일 실행의 '판정 기준' 단계: 후보마다 신호를 계산해 finding["policy_signals"] 에 저장

priority.compute 가 evaluate 를 불러 cap 을 따른다(참고 > 검토 > 그대로). 신호는 근거 해시(evidence_hash)에 묶는다.
"""
from __future__ import annotations

import re
import tomllib
from functools import lru_cache
from pathlib import Path

POLICY_TOML = Path(__file__).with_name("policy.toml")
SIGNAL_VERSION = 1
EFFECTS = ("참고", "검토", "표시")
# 신호를 계산할 후보: 규칙 후보 등급, LLM 선별·판정을 받은 공고
CANDIDATE_GRADES = ("A", "T", "S", "M", "P", "B")
LEGIT_COMPAT = "기존 설비 호환"
LEGIT_INSTALL = "설치·시공 지침 인용"
LEGIT_EQUIV = "동등 이상 허용"
M_GRADES = ("M",)
_SCREEN_REASON = re.compile(r"LLM 선별: .*? — \[(.+?)\] (.+)$", re.S)


# ---------------------------------------------------------------- 설정


@lru_cache(maxsize=8)
def _load(path: str) -> dict:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    secs = {k: v for k, v in raw.items() if isinstance(v, dict) and "no" in v}
    for k, v in secs.items():
        v.setdefault("enabled", True)
        v["key"] = k
        if v.get("effect") and v["effect"] not in EFFECTS:
            raise ValueError(f"policy.toml [{k}] effect '{v['effect']}' — {EFFECTS} 중 하나")
    raw["_criteria"] = sorted(secs.values(), key=lambda s: s["no"])
    import hashlib

    raw["_hash"] = hashlib.sha1(Path(path).read_bytes()).hexdigest()[:12]  # 설정이 바뀌면 저장된 신호를 다시 계산
    raw["_re"] = _compile(secs)
    return raw


def _compile(secs: dict) -> dict:
    flags = re.I
    c = {}
    for key, field in (("c2_mandate_and_equiv", "equiv"), ("c4_internal_selection", "pattern"), ("c5_prespec_only", "source"),
                       ("c6_private_agent", "pattern"), ("c7_install_manual", "pattern"), ("c8_compat", "existing"),
                       ("c8_compat", "compat"), ("c7_install_manual", "context")):
        s = secs.get(key) or {}
        if s.get(field):
            c[f"{key}.{field}"] = re.compile(s[field], flags)
    s2 = secs.get("c2_mandate_and_equiv") or {}
    for field in ("bound", "negated", "material_before", "material_after", "exclude_context"):
        if s2.get(field):
            c[f"c2_mandate_and_equiv.{field}"] = re.compile(s2[field], flags)
    cats = (secs.get("c3_single_model_items") or {}).get("categories") or {}
    c["c3.categories"] = [(name, re.compile(pat, flags)) for name, pat in cats.items()]
    return c


def load(path: Path | str | None = None) -> dict:
    """policy.toml(기본: g2b/policy.toml). 환경 변수 G2B_POLICY 로 다른 파일을 쓸 수 있다."""
    import os

    return _load(str(path or os.environ.get("G2B_POLICY") or POLICY_TOML))


def criteria(cfg: dict | None = None) -> list[dict]:
    return (cfg or load())["_criteria"]


def section(cfg: dict, key: str) -> dict:
    return next((s for s in cfg["_criteria"] if s["key"] == key), {"enabled": False})


def _on(cfg: dict, key: str) -> bool:
    return bool(section(cfg, key).get("enabled"))


# ---------------------------------------------------------------- 신호 추출(원문 → 코드)


def _clip(s: str, n: int = 160) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _around(text: str, a: int, b: int, pad: int = 70) -> str:
    return _clip(text[max(0, a - pad): b + pad], 2 * pad + (b - a) + 2)


def _locate(text: str, snippet: str) -> int:
    from .llm_judge import _locate as loc

    return loc(text, snippet)


def evidence(v: dict) -> list[tuple[str, str]]:
    """위반을 뒷받침하는 인용: 요구 규격 역할의 규칙 근거. 없으면 LLM 선별 인용과 LLM 판정 인용(동등 이상 문구 제외)."""
    hits = [h for h in (v.get("hits") or []) if (h.get("role") or "requirement") == "requirement"]
    ev = [(h.get("source") or "", h.get("snippet") or "") for h in hits]
    if ev:
        return ev
    for r in v.get("reasons") or []:
        m = _SCREEN_REASON.search(str(r))
        if m:
            ev.append((m.group(1), m.group(2)))
    cfg = load()
    eq = cfg["_re"].get("c2_mandate_and_equiv.equiv")
    for q in (v.get("llm") or {}).get("quotes") or []:
        t = q.get("text") or ""
        if t and not (eq and eq.search(t)):
            ev.append((q.get("file") or "", t))
    return ev


def _legit_all(llm: dict | None) -> set[str]:
    """LLM 판정(최종·각 회차)이 든 정당 사유 전부."""
    llm = llm or {}
    out = set(map(str, llm.get("legit_reasons") or []))
    for vt in llm.get("votes") or []:
        out |= set(map(str, (vt or {}).get("legit_reasons") or []))
    return out


def _item_text(v: dict, docs: list[tuple[str, str]] | None) -> str:
    """품목 범주를 볼 글: 공고명 + 공고상세 '품목' 줄 + 근거 히트의 품목명."""
    title = (v.get("meta") or {}).get("bidNtceNm") or ""
    parts = [title]
    for n, t in docs or []:
        if n.startswith("00_공고상세") and t:
            parts += re.findall(r"(?m)^\s*품목\s*:\s*([^\n]*)", t)
    parts += [h.get("product") or "" for h in (v.get("hits") or []) if (h.get("role") or "requirement") == "requirement"]
    return " / ".join(p for p in parts if p)


_MODEL_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9-]{3,}")


def evidence_keys(v: dict) -> tuple[set[str], list[str]]:
    """근거가 가리키는 상표·모델(대문자)과 LLM 이 그대로 옮긴 인용 문장들. 사전규격 전용 여부(기준 5)를 볼 때 쓴다."""
    keys: set[str] = set()
    quotes: list[str] = []
    hits = [h for h in (v.get("hits") or []) if (h.get("role") or "requirement") == "requirement"]
    for h in hits:
        keys |= {str(m).upper() for m in h.get("models") or [] if len(str(m)) >= 3}
        if len(str(h.get("matched") or "")) >= 2:
            keys.add(str(h["matched"]).upper())
    if not hits:
        for r in v.get("reasons") or []:
            if "LLM 선별:" in str(r):
                keys |= {t.upper() for t in _MODEL_TOKEN.findall(str(r))}
        for q in (v.get("llm") or {}).get("quotes") or []:
            t = q.get("text") or ""
            keys |= {x.upper() for x in _MODEL_TOKEN.findall(t)}
            if len(t) >= 15:
                quotes.append(t)
    return keys, quotes


def _in_main(v: dict, main: dict[str, str]) -> bool:
    """사전규격 쪽 근거가 본 공고 첨부에도 있는지: 근거의 상표·모델이나 LLM 인용 문장이 본 공고 문서에 나오면 있다고 본다."""
    if not main:
        return False
    keys, quotes = evidence_keys(v)
    nq = [re.sub(r"\s+", "", q) for q in quotes]
    for t in main.values():
        up = t.upper()
        if any(re.search(r"(?<![A-Z0-9])" + re.escape(k) + r"(?![A-Z0-9])", up) for k in keys):
            return True
        if nq:
            nt = re.sub(r"\s+", "", t)
            if any(q in nt for q in nq):
                return True
    return False


def _find_equiv(text: str, cfg: dict) -> re.Match | None:
    """제조사에 묶이지 않고 부정되지 않은 동등 이상 문구."""
    r = cfg["_re"]
    eq, bound, neg = r.get("c2_mandate_and_equiv.equiv"), r.get("c2_mandate_and_equiv.bound"), r.get("c2_mandate_and_equiv.negated")
    if not eq:
        return None
    for m in eq.finditer(text or ""):
        before = text[max(0, m.start() - 30): m.start()]
        after = text[m.end(): m.end() + 40]
        if bound and bound.search(before):
            continue
        if neg and neg.search(after):
            continue
        mb, ma = r.get("c2_mandate_and_equiv.material_before"), r.get("c2_mandate_and_equiv.material_after")
        if (mb and mb.search(before)) or (ma and ma.search(after)):
            continue  # 재료·부품 규격의 동등 이상
        ex = r.get("c2_mandate_and_equiv.exclude_context")
        if ex and ex.search(before + " " + after[:30]):
            continue  # 하자 교환 문맥
        return m
    return None


def signals(v: dict, docs: list[tuple[str, str]] | None = None, cfg: dict | None = None) -> dict:
    """원문(docs: (출처, 텍스트))에서 기준별 신호를 뽑는다. docs 가 없으면 인용 발췌·공고명만으로 본다(약한 판정)."""
    from . import detect

    cfg = cfg or load()
    R = cfg["_re"]
    meta = v.get("meta") or {}
    title = meta.get("bidNtceNm") or ""
    texts = {n: t for n, t in (docs or []) if t}
    ev = evidence(v)
    out: dict = {"v": SIGNAL_VERSION, "cfg": cfg.get("_hash"), "evidence_hash": v.get("evidence_hash"), "docs": bool(texts),
                 "n_evidence": len(ev)}

    # 1 수의계약
    su = None
    if texts:
        su = detect.suui_info(meta, list(texts.items()), v.get("price"))
    if su is None and (v.get("suui") or "수의" in str(meta.get("cntrctCnclsMthdNm") or "")):
        su = dict(v.get("suui") or {})
        su.setdefault("method", str(meta.get("cntrctCnclsMthdNm") or ""))
        su.setdefault("price", float(v.get("price") or 0))
        su.setdefault("one", False)
        su.setdefault("legit", "")
    if su is not None:
        p = float(v.get("price") or su.get("price") or 0)
        out["suui"] = {"method": su.get("method") or str(meta.get("cntrctCnclsMthdNm") or ""), "reason": su.get("reason") or "",
                       "price": p, "one": bool(su.get("one")), "legit": su.get("legit") or ""}

    # 3 품목 범주
    it = _item_text(v, docs)
    for name, rx in R.get("c3.categories") or []:
        m = rx.search(it)
        if m:
            out["category"] = {"name": name, "matched": m.group(0), "text": _clip(it, 120)}
            break

    # 근거가 있는 문서(위치)와 그 주변
    ev_docs = []  # (source, text, pos, snippet)
    for src, snip in ev:
        t = texts.get(src)
        if t:
            ev_docs.append((src, t, _locate(t, snip), snip))
        else:
            ev_docs.append((src, snip, 0, snip))

    # 2 강제 + 동등 이상
    mandate = any(h.get("mandate") for h in (v.get("hits") or []) if (h.get("role") or "requirement") == "requirement") \
        or any(detect.MANDATE.search(s) for _, s in ev)
    seen = set()
    pool2 = [(s, t) for s, t, _, _ in ev_docs]
    if section(cfg, "c2_mandate_and_equiv").get("notice_docs", True):
        pool2 += [(n, t) for n, t in texts.items() if n.startswith("00_공고상세") or (v.get("doc_types") or {}).get(n) == "notice"
                  or re.search(r"공고(?:문|서)", n)]
    for src, t in pool2:
        if src in seen:
            continue
        seen.add(src)
        m = _find_equiv(t, cfg)
        if m:
            out["equiv"] = {"source": src, "quote": _around(t, m.start(), m.end()), "mandate": bool(mandate)}
            break

    # 4 내부 선정 절차
    rx = R.get("c4_internal_selection.pattern")
    if rx:
        pool = [(s, t) for s, t, _, _ in ev_docs] + [(n, t) for n, t in texts.items() if n.startswith("00_공고상세")]
        for src, t in pool:
            m = rx.search(t)
            if m:
                out["selection"] = {"source": src, "quote": _around(t, m.start(), m.end())}
                break

    # 5 근거가 사전규격·발주계획 첨부에만
    rx = R.get("c5_prespec_only.source")
    if rx and ev:
        srcs = sorted({s for s, _ in ev})
        main = {n: t for n, t in texts.items() if not rx.search(n) and n != "공고명"}
        if all(rx.search(s or "") for s in srcs) and not _in_main(v, main):
            out["prespec_only"] = {"sources": srcs[:4]}

    # 6 보조사업 입찰대행·민간대행
    rx = R.get("c6_private_agent.pattern")
    if rx:
        heads = [("공고명", title)] + [(n, t[:6000]) for n, t in texts.items()
                                     if n.startswith("00_공고상세") or (v.get("doc_types") or {}).get(n) == "notice"]
        for src, t in heads:
            m = rx.search(t or "")
            if m:
                out["private_agent"] = {"source": src, "quote": _around(t, m.start(), m.end(), 50)}
                break

    # 7 설치 지침 문맥 / 8 기존 설비 문장 — 인용 문장 앞뒤
    w7 = int(section(cfg, "c7_install_manual").get("window") or 300)
    s8 = section(cfg, "c8_compat")
    w8, near = int(s8.get("window") or 300), int(s8.get("near") or 80)
    rx7, ctx7 = R.get("c7_install_manual.pattern"), R.get("c7_install_manual.context")
    rx8, rxc = R.get("c8_compat.existing"), R.get("c8_compat.compat")
    for src, t, pos, snip in ev_docs:
        def seg_of(w):
            return t[max(0, pos - w): pos + len(snip) + w] if pos >= 0 else snip
        if rx7 and "install" not in out:
            seg = seg_of(w7)
            m = rx7.search(seg)
            if m and (ctx7 is None or ctx7.search(seg)):
                out["install"] = {"source": src, "quote": _around(seg, m.start(), m.end())}
        if rx8 and rxc and "existing" not in out:
            seg = seg_of(w8)
            for m in rx8.finditer(seg):
                around = seg[max(0, m.start() - near): m.end() + near]
                if rxc.search(around) or re.search(r"증설", m.group(0)):
                    out["existing"] = {"source": src, "quote": _around(seg, m.start(), m.end())}
                    break
        if rxc and "compat" not in out:
            m = rxc.search(snip)
            if m:
                out["compat"] = {"source": src, "quote": _around(snip, m.start(), m.end())}
    return out


# ---------------------------------------------------------------- 평가


def _fresh(sig: dict | None, v: dict, cfg: dict) -> bool:
    """저장된 신호를 그대로 써도 되는지: 근거 해시·신호 판·설정 파일이 같아야 한다."""
    return bool(sig) and sig.get("evidence_hash") == v.get("evidence_hash") and sig.get("v") == SIGNAL_VERSION \
        and sig.get("cfg") == cfg.get("_hash")


def _won(p: float) -> str:
    return f"{int(p):,}원" if p else "금액 미상"


def evaluate(v: dict | None, sig: dict | None = None, cfg: dict | None = None, *, prespec_case: bool = False) -> dict:
    """기준을 적용한 결과. sig 가 없으면 finding 에 저장된 신호(근거 해시가 같을 때), 그것도 없으면 원문 없이 계산.
    반환 {"applied": [{no, name, effect, why, basis}], "cap": "참고"|"검토"|None, "marks": [str], "llm_compat_override": bool}"""
    v = v or {}
    cfg = cfg or load()
    if sig is None:
        s0 = v.get("policy_signals")
        sig = s0 if _fresh(s0, v, cfg) else signals(v, None, cfg)
    applied: list[dict] = []
    legit = _legit_all(v.get("llm"))
    brand = (v.get("grade") or "-") not in M_GRADES  # 기준 2·3·5·7·8 은 상표·모델 지정 계열에만(M 은 계약 방법 문제)

    def add(key: str, why: str, effect: str | None = None):
        s = section(cfg, key)
        if not s.get("enabled"):
            return
        applied.append({"no": s["no"], "name": s.get("name", key), "effect": effect or s.get("effect") or "표시",
                        "why": why, "basis": s.get("basis", "")})

    # 1 수의계약(사전규격 의견 사건은 계약 방법과 무관)
    su = sig.get("suui")
    if su and not prespec_case:
        s1 = section(cfg, "c1_suui")
        lim = float(s1.get("min_price") or 20_000_000)
        p = float(su.get("price") or 0)
        m = su.get("method") or "수의계약"
        if su.get("legit"):
            add("c1_suui", f"수의계약 사유에 정당 사유 문구 '{su['legit']}'({m}) — 사유가 맞는지 확인", s1.get("legit_effect") or "검토")
        elif su.get("one"):
            add("c1_suui", f"수의계약 1인 견적·수의시담({m}, {_won(p)}) — 상대방을 정해 사는 구조")
        elif not p:
            add("c1_suui", f"수의계약({m}), 추정가격 미상 — 견적 경쟁인지 확인")
        elif p <= lim:
            add("c1_suui", f"소액 수의계약({m}, {_won(p)} ≤ {_won(lim)}) — 1인 견적 가능 금액")
        else:
            add("c1_suui", f"수의계약 견적 경쟁({m}, {_won(p)}) — 입찰과 같이 상표 지정 금지 적용", "표시")
    # 2 강제 + 동등 이상
    eq = sig.get("equiv")
    if eq and brand:
        lead = "강제 문구와 '동등 이상' 문구가 함께 있음" if eq.get("mandate") else "근거 문서에 '동등 이상' 문구가 있음"
        add("c2_mandate_and_equiv", f"{lead} — 허용 범위 확인: [{eq.get('source', '')[:40]}] \"{eq.get('quote', '')[:120]}\"")
    # 3 단일 모델이 흔한 품목
    cat = sig.get("category")
    if cat and brand:
        add("c3_single_model_items", f"단일 모델이 흔한 품목({cat['name']}: '{cat['matched']}') — 특정 모델이 필요한 사정이 있는지 확인")
    # 4 내부 선정 절차(표시만)
    sel = sig.get("selection")
    if sel:
        lab = section(cfg, "c4_internal_selection").get("label") or "내부 선정 절차 언급 — 법정 예외 아님"
        add("c4_internal_selection", f"{lab}: \"{sel.get('quote', '')[:100]}\"")
    # 5 사전규격 전용 근거(사전규격 의견 사건은 그 자체가 사전규격이라 제외)
    pre = sig.get("prespec_only")
    if pre and brand and not prespec_case:
        add("c5_prespec_only", "근거가 사전규격·발주계획 첨부에만 있음 — 본 공고에서 고쳐졌을 수 있음: " + ", ".join(x[:40] for x in pre["sources"][:2]))
    # 6 보조사업 대행
    pa = sig.get("private_agent")
    if pa:
        add("c6_private_agent", f"보조사업 입찰대행·민간대행(실제 구매자 민간): \"{pa.get('quote', '')[:100]}\"")
    # 7 설치 지침 문맥
    ins = sig.get("install")
    if brand and (ins or LEGIT_INSTALL in legit):
        why = (f"제조사 설치 지침·매뉴얼 문맥: \"{ins['quote'][:110]}\"" if ins else "LLM 이 '설치·시공 지침 인용'을 정당 사유로 제시")
        add("c7_install_manual", why + " — 옮겨 쓴 문장인지 확인")
    # 8 기존 설비 호환
    ex = sig.get("existing") if brand else None
    override = False
    if ex:
        s8 = section(cfg, "c8_compat")
        if LEGIT_COMPAT in legit:
            add("c8_compat", f"기존 설비 문장 + LLM 정당 사유 '기존 설비 호환': \"{ex['quote'][:100]}\"")
        else:
            add("c8_compat", f"근거 주변에 기존 설비 문장: \"{ex['quote'][:100]}\" — 호환이 필요한 기존 설비인지 확인",
                s8.get("weak_effect") or "검토")
    elif brand and LEGIT_COMPAT in legit and _on(cfg, "c8_compat"):
        override = True  # LLM 이 '기존 설비 호환'을 들었지만 원문에 기존 설비 문장이 없음 → 정당 사유 아님
        add("c8_compat", "LLM 은 '기존 설비 호환'을 정당 사유로 봤으나 근거 주변에 기존 설비 문장이 없음 — 성능 요구의 호환은 정당 사유 아님",
            "표시")
    cap = "참고" if any(a["effect"] == "참고" for a in applied) else "검토" if any(a["effect"] == "검토" for a in applied) else None
    marks = [a["why"] for a in applied if a["effect"] == "표시"]
    return {"applied": applied, "cap": cap, "marks": marks, "llm_compat_override": override,
            "nos": sorted({a["no"] for a in applied})}


def one_line(res: dict) -> str:
    """일일 보고·목록용 한 줄: '기준 1·5: …'."""
    if not res or not res.get("applied"):
        return ""
    return "; ".join(f"기준 {a['no']}({a['effect']}) {a['why']}" for a in res["applied"])


def memo_lines(res: dict) -> list[str]:
    """review.md 의 '적용된 판정 기준' 절."""
    if not res or not res.get("applied"):
        return ["- 적용된 추가 기준 없음(기본 추천 조건만 — 기준 9)"]
    return [f"- 기준 {a['no']} {a['name']} → {a['effect']}: {a['why']}\n  - 근거: {a['basis']}" for a in res["applied"]]


def check_lines(res: dict) -> list[str]:
    """review.md '보내기 전에 볼 것': 적용된 기준마다 사람이 원문에서 확인할 것."""
    tips = {
        1: "수의계약 안내공고에서 견적 제출 방식(전자조달 2인 이상 견적인지)과 추정가격을 확인한다.",
        2: "'동등 이상' 문구가 지정된 상표·모델에도 적용되는지(별도 조항인지, 제조사를 묶었는지) 원문에서 확인한다.",
        3: "특정 모델이 필요한 사정(기존 장비·시약 호환, 의료 안전, 연구 재현성 등)이 공고·규격서에 적혀 있는지 확인한다.",
        4: "선정 절차 언급은 정당 사유로 보지 않는다. 공문 본문에서 이를 언급할지 정한다.",
        5: "본 공고 첨부(규격서·시방서)에 같은 문구가 있는지 확인한다. 없으면 이미 고쳐진 것이다.",
        6: "실제 구매자(계약 당사자)가 민간 보조사업자인지 공고문에서 확인한다.",
        7: "문장이 제조사 설치 지침·매뉴얼을 옮긴 것(시공 품질 기준)인지, 제품을 강제하는 것인지 앞뒤 문단을 읽는다.",
        8: "기존 설비(이미 설치된 장비)와의 호환이 필요한지, 그 설비가 실제로 있는지 확인한다.",
    }
    seen, out = set(), []
    for a in (res or {}).get("applied") or []:
        if a["no"] in tips and a["no"] not in seen:
            seen.add(a["no"])
            out.append(f"- [ ] (기준 {a['no']}) {tips[a['no']]}")
    return out


# ---------------------------------------------------------------- 일일 실행 단계


def is_candidate(v: dict) -> bool:
    return (v.get("grade") in CANDIDATE_GRADES or bool(v.get("screened")) or bool(v.get("llm"))) and not v.get("undecidable")


def apply_all(findings_path: Path | None = None, docs_fn=None) -> dict:
    """후보마다 원문에서 신호를 뽑아 finding["policy_signals"] 에 저장한다(근거 해시가 같으면 다시 계산하지 않음).
    docs_fn(nid, title) → [(출처, 텍스트)] (기본: cli._docs_from_cache — 탐지와 같은 문서 목록)."""
    import json
    from . import scope

    if docs_fn is None:
        from .cli import _docs_from_cache as docs_fn  # noqa: N813
    if findings_path is None:
        from . import cases

        findings_path = cases.FINDINGS  # 시험은 cases.FINDINGS 를 바꿔 쓴다
    fp = Path(findings_path)
    if not fp.exists():
        return {"candidates": 0, "computed": 0, "kept": 0, "by_signal": {}}
    findings = json.loads(fp.read_text())
    cfg = load()
    st = {"candidates": 0, "computed": 0, "kept": 0, "by_signal": {}}
    for nid, v in findings.items():
        if not scope.included(v) or not is_candidate(v):
            continue
        st["candidates"] += 1
        old = v.get("policy_signals") or {}
        if _fresh(old, v, cfg) and old.get("docs") and old.get("n_evidence") == len(evidence(v)):
            st["kept"] += 1
            sig = old
        else:
            docs = docs_fn(nid, (v.get("meta") or {}).get("bidNtceNm") or "")
            sig = signals(v, docs, cfg)
            v["policy_signals"] = sig
            st["computed"] += 1
        for k in ("suui", "category", "equiv", "selection", "prespec_only", "private_agent", "install", "existing"):
            if sig.get(k):
                st["by_signal"][k] = st["by_signal"].get(k, 0) + 1
    fp.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return st
