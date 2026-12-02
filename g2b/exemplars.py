"""라벨을 기억으로(v2): 평가 라벨(tests/eval/labels.json)의 판정 사례를 추출 프롬프트의 예시로 쓴다.

- 사례 은행: 라벨마다 {id, split, 결론(공문 대상/경계/대상 아님), 유형 태그, 근거 인용, 메모}.
- 고르기: 공고의 후보 줄·공고명과 사례 근거의 문자 2-gram 유사도 + 유형 태그 겹침. 공문 대상 1건 이상, 유형이 겹치지 않게.
- 누출 방지: select(exclude_ids=…, exclude_splits=…) — 평가 때는 시험 대상 공고와 그 split 의 라벨 전부를 빼야 한다.
  환경변수 G2B_EXEMPLAR_EXCLUDE_SPLITS(쉼표 구분)가 있으면 그 split 도 늘 뺀다(평가 스크립트용). G2B_EXEMPLARS=0 이면 예시를 쓰지 않는다.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path

LABELS = Path(__file__).resolve().parent.parent / "tests" / "eval" / "labels.json"

# 유형 태그: (태그, 정규식 — category·note·evidence 에서 찾음)
TAGS = [
    ("동등 이상", r"동등|동급|or equal|이상 사양|대체"),
    ("기존·대상 설비", r"기존|호환|협약|증설|부착|대상 설비|유지보수 대상"),
    ("품목표", r"품목표|식자재|의약|시약|치료재료|수술재료|단가계약|품목마다"),
    ("구성품", r"구성품|부품|BOM|모듈|센서|칩"),
    ("수의계약", r"수의|견적"),
    ("소프트웨어·소모품", r"소프트웨어|S/W|라이선스|소모품|토너|부속"),
    ("복수 제조사", r"복수|여러 제조사|열거|또는"),
    ("다른 뜻", r"브랜드 아님|건물명|상호|마력|곡명|범용 표기"),
    ("강제 표현", r"강제|반드시|제품으로 한다|한정|인정하지 않"),
    ("단일 지정", r"단일|하나만|만 기재|지정"),
    ("우수조달", r"우수조달|우수제품|제3자단가|혁신제품|성능인증"),
    ("공공 아님", r"공공기관 아님|사립|비공공|적용 대상 아님"),
]


def _verdict(lab: dict) -> str:
    pos = lab.get("actionable") is True or (lab.get("actionable") is None and lab.get("expect") in ("A", "T"))
    if pos:
        return "경계(공문 대상으로 봄)" if lab.get("borderline") else "공문 대상"
    return "경계(공문 대상 아님)" if lab.get("borderline") else "공문 대상 아님"


def _tags(text: str) -> set[str]:
    return {t for t, rx in TAGS if re.search(rx, text, re.I)}


def _grams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s or "")
    return {s[i : i + 2] for i in range(len(s) - 1)}


@lru_cache(maxsize=4)
def _bank(path: str = str(LABELS)) -> tuple:
    try:
        labs = json.loads(Path(path).read_text())["labels"]
    except (OSError, ValueError, KeyError):
        return ()
    out = []
    for lab in labs:
        if lab.get("expect") == "M" or str(lab.get("category", "")).startswith("M "):
            continue  # 계약방법(M) 사례는 상표 지정 추출과 무관
        ev = str(lab.get("evidence") or "")
        if len(ev) < 20:
            continue
        txt = f"{lab.get('category', '')} {lab.get('note', '')} {ev}"
        out.append({"id": lab["id"], "split": lab.get("split", "dev"), "verdict": _verdict(lab),
                    "category": str(lab.get("category", "")), "evidence": ev, "note": str(lab.get("note") or ""),
                    "tags": frozenset(_tags(txt)), "grams": frozenset(_grams(ev[:600]))})
    return tuple(out)


def _env_excluded() -> set[str]:
    return {s.strip() for s in os.environ.get("G2B_EXEMPLAR_EXCLUDE_SPLITS", "").split(",") if s.strip()}


def _split_family(s: str) -> set[str]:
    return {"holdout_a", "holdout_b", "holdout"} if s.startswith("holdout") and s != "holdout2" else {s}


def select(query: str, k: int = 4, exclude_ids: set[str] | None = None, exclude_splits: set[str] | None = None,
           path: str = str(LABELS)) -> list[dict]:
    """query(공고명 + 후보 줄)와 가까운 사례 k개. 공문 대상 1건 이상, 같은 태그 조합은 한 번만."""
    if os.environ.get("G2B_EXEMPLARS", "1") == "0" or k <= 0:
        return []
    ex_ids = {x.split("-")[0] for x in (exclude_ids or set())}
    ex_sp: set[str] = set()
    for s in (exclude_splits or set()) | _env_excluded():
        ex_sp |= _split_family(s)
    qg, qt = _grams(query[:4000]), _tags(query)
    scored = []
    for e in _bank(path):
        if e["id"].split("-")[0] in ex_ids or e["split"] in ex_sp:
            continue
        inter = len(qg & e["grams"])
        sim = inter / (len(e["grams"]) ** 0.5 * max(1, len(qg)) ** 0.5) if e["grams"] else 0.0
        sim += 0.05 * len(qt & e["tags"])
        scored.append((sim, e["id"], e))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out, seen_tags = [], set()
    pos = next((e for _, _, e in scored if e["verdict"].startswith("공문 대상")), None)
    if pos:
        out.append(pos)
        seen_tags.add(pos["tags"])
    for _, _, e in scored:
        if len(out) >= k:
            break
        if e in out or e["tags"] in seen_tags:
            continue
        out.append(e)
        seen_tags.add(e["tags"])
    return out


def render(exs: list[dict], limit: int = 420) -> str:
    """프롬프트용 텍스트(자료가 아니라 과거 판정 예시임을 밝힌다)."""
    if not exs:
        return ""
    L = ["[과거 판정 사례 — 이 공고와 비슷한 유형. 판정 방식의 참고용이며 이 공고의 사실이 아니다]"]
    for i, e in enumerate(exs, 1):
        ev = re.sub(r"\s+", " ", e["evidence"])[:limit]
        L.append(f"사례{i} 결론: {e['verdict']} / 유형: {e['category'][:60]}" + (f" / 태그: {', '.join(sorted(e['tags']))}" if e["tags"] else ""))
        L.append(f"  근거: {ev}")
    return "\n".join(L)
