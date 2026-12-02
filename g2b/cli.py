"""첨부 파싱 + 탐지 → 보고서.

  python -m g2b scan [--llm]      # data/raw/<공고번호-차수>/ 전체 검사(--llm: A/T/M/B 후보에 LLM 2차 판정)
  python -m g2b scan-dir <폴더>   # 직접 받은 파일 폴더 검사
"""
from __future__ import annotations

import argparse
import csv
import re
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from . import detect, extract
from . import grades as G

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
NOTICES = DATA / "notices.jsonl"
RAW = DATA / "raw"
TEXT = DATA / "text"
META_FIELDS = ["bidNtceNm", "ntceInsttNm", "dminsttNm", "bidNtceDt", "cntrctCnclsMthdNm", "presmptPrce", "bidNtceDtlUrl"]


def notice_id(item: dict) -> str:
    return f"{item.get('bidNtceNo', 'unknown')}-{item.get('bidNtceOrd', '000')}"


def _load_notices() -> dict[str, dict]:
    out = {}
    if NOTICES.exists():
        for line in NOTICES.read_text().splitlines():
            if line.strip():
                it = json.loads(line)
                out[notice_id(it)] = it
    return out


PARSE_CACHE = DATA / "parse_cache"


def _folder_signature(folder: Path) -> list:
    """첨부 파일 구성과 파서 코드가 그대로인지 판별하는 값."""
    sig = [[p.name, p.stat().st_size, p.stat().st_mtime_ns] for p in sorted(folder.iterdir()) if p.is_file()]
    code = [Path(extract.__file__).stat().st_mtime_ns]
    ocr = Path(extract.__file__).with_name("ocr.py")
    if ocr.exists():
        code.append(ocr.stat().st_mtime_ns)
    return [sig, code]


def _scan_folder(folder: Path, text_dir: Path):
    """파싱 결과를 공고 단위로 캐시한다. 첨부나 파서가 바뀌지 않았으면 다시 파싱하지 않는다."""
    cache = PARSE_CACHE / f"{text_dir.parent.name}__{folder.name}.json"
    sig = _folder_signature(folder)
    if cache.exists():
        try:
            c = json.loads(cache.read_text())
            if c.get("sig") == sig:
                return [tuple(d) for d in c["docs"]], c["stats"]
        except (ValueError, KeyError):
            pass
    docs, stats = _parse_folder(folder, text_dir)
    PARSE_CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"sig": sig, "docs": docs, "stats": stats}, ensure_ascii=False))
    return docs, stats


def _parse_folder(folder: Path, text_dir: Path):
    """폴더 하나(=공고 하나)의 모든 파일을 파싱. (docs, 파싱 통계) 반환."""
    docs, stats = [], {"files": 0, "ok": 0, "errors": [], "skipped": [], "ocr": []}
    for p in sorted(folder.iterdir()):
        if not p.is_file() or p.name.endswith(("_ERROR.txt", ".part")) or p.name.startswith("."):
            continue
        res = extract.extract_file(p)
        # 사전규격·발주계획 첨부(공고 밖)는 출처 앞에 단계 이름을 붙여 공고 본문과 구분한다
        outside = re.match(r"^(사전규격|발주계획)", p.name)
        for node in res.flat():
            if node.kind == "zip" and not node.error:
                continue
            name = node.name
            if outside and not name.startswith(outside.group(1)):
                name = f"{outside.group(1)}/{name}"
            if getattr(node, "skipped", False):  # 도면·이미지 전용 등 '대상 아님'(파싱 실패가 아님)
                stats["skipped"].append(f"{name}: {getattr(node, 'note', '') or '대상 아님'}")
                continue
            stats["files"] += 1
            if (getattr(node, "note", "") or "").startswith("OCR") and not node.error:
                stats["ocr"].append(name)
            if node.error:
                stats["errors"].append(f"{name}: {node.error}")
            elif node.text.strip():
                stats["ok"] += 1
                docs.append((name, node.text))
        text_dir.mkdir(parents=True, exist_ok=True)
        (text_dir / (p.name + ".txt")).write_text(res.all_text())
    return docs, stats


def _write_report(rows: list[dict], findings: dict, out_csv: Path, out_json: Path):
    rows.sort(key=lambda r: (G.order(r["등급"]), r["공고번호"]))
    with out_csv.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    out_json.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    keys = G.all_seen(r["등급"] for r in rows)
    by = {g: sum(r["등급"] == g for r in rows) for g in keys}
    perr = sum(r["파싱실패"] for r in rows)
    pall = sum(r["파일수"] for r in rows)
    pskip = sum(r.get("대상아님", 0) for r in rows)
    pocr = sum(r.get("OCR", 0) for r in rows)
    print(f"공고 {len(rows)}건: " + " / ".join(f"{g if g != '-' else '해당없음'} {by[g]}" for g in keys))
    print(f"파일 {pall}개 중 파싱 실패 {perr}개, OCR {pocr}개 / 대상 아님(별도) {pskip}개")
    att = {s: sum(r.get("첨부상태") == s for r in rows) for s in ATTACH_STATES}
    att["미기록"] = sum(not r.get("첨부상태") for r in rows)
    und = sum(bool(r.get("판단불가")) for r in rows)
    print("첨부: " + " / ".join(f"{k} {v}" for k, v in att.items()) + f" — 판단 불가(탐지 제외) {und}건")
    out_md = out_csv.with_suffix(".md")
    out_md.write_text(_summary_md(rows, by, pall, perr, pskip, pocr, att, und))
    print(f"→ {out_md}\n→ {out_csv}\n→ {out_json}")


_COMP = None
EXEMPT = re.compile(r"우수제품|우수조달|성능인증|신제품\s*인증|\bNEP\b|\bNET\b|혁신제품|기술개발제품|조합\s*추천")


def competition_items(nid: str) -> tuple[list[str], float]:
    """공고 상세의 세부품명번호를 경쟁제품 지정 목록과 대조. (경쟁제품명 목록, 추정가격) 반환."""
    global _COMP
    if _COMP is None:
        p = DATA / "competition_products_2026.json"
        _COMP = json.loads(p.read_text()) if p.exists() else {}
    dp = DATA / "detail" / f"{nid}.json"
    if not dp.exists():
        return [], 0.0
    d = json.loads(dp.read_text())
    names = []
    for it in d.get("dmItemItemList") or []:
        no = str(it.get("dtlsPrnmNo") or "")
        if no in _COMP:
            names.append(f"{_COMP[no]['name']}({no})")
    price = (d.get("dmItemMap") or {}).get("prspPrce") or 0
    return sorted(set(names)), float(price or 0)


GRADE_DESC = G.DESC  # 등급 목록은 g2b/grades.py 한 곳에서 관리


def _summary_md(rows, by, pall, perr, pskip=0, pocr=0, att=None, und=0) -> str:
    L = [f"# 탐지 요약 ({datetime.now():%Y-%m-%d %H:%M})", "",
         f"공고 {len(rows)}건, 파일 {pall}개(파싱 실패 {perr}개, OCR로 읽음 {pocr}개), 대상 아님(도면 등) {pskip}개 별도", "",
         "등급: " + " / ".join(f"{g} {by[g]}" for g in by), ""]
    if att:
        L += ["첨부: " + " / ".join(f"{k} {v}" for k, v in att.items()) + f" — 판단 불가(탐지 제외) {und}건", ""]
    for g in [k for k in by if k != "-"]:
        sel = [r for r in rows if r["등급"] == g]
        if not sel and g not in GRADE_DESC:
            continue
        L += [f"## {g} — {G.desc(g)}: {len(sel)}건", ""]
        for r in sel:
            L += [f"- **{r['공고번호']}** {r['공고명']} / {r['수요기관']}",
                  f"  - 브랜드: {r['브랜드'] or '-'} / 모델: {r['모델'] or '-'} / 경쟁제품: {r['경쟁제품'] or '-'}"]
            if r["근거1"]:
                L.append(f"  - 근거: {r['근거1'][:260]}")
            if r.get("M사유"):
                L.append(f"  - M 사유: {r['M사유']}")
        L.append("")
    sel = [r for r in rows if r.get("판단불가")]
    if sel:
        L += [f"## 판단 불가(첨부 없음·연계기관 — 탐지 제외): {len(sel)}건", ""]
        L += [f"- {r['공고번호']} {r['공고명']} / {r['수요기관']}: {r['판단불가']}" for r in sel]
        L.append("")
    return "\n".join(L)


def _row(nid: str, meta: dict, f: detect.Finding, stats: dict) -> dict:
    top = [h for h in f.hits if h.models][:3] or f.hits[:3]
    return {
        "등급": f.grade,
        "공고번호": nid,
        "공고명": meta.get("bidNtceNm", ""),
        "수요기관": meta.get("dminsttNm", ""),
        "공고일": meta.get("bidNtceDt", ""),
        "계약방법": meta.get("cntrctCnclsMthdNm", ""),
        "직접생산요구": "Y" if f.direct_prod else "",
        "제조업체제한": "Y" if f.mfg_only else "",
        "경쟁제품": ", ".join(getattr(f, "comp", [])),
        "추정가격": int(getattr(f, "price", 0)),
        "브랜드": ", ".join(f.brands) or ("(모델단독)" if any(getattr(h, "model_only", False) for h in f.hits) else ""),
        "모델": ", ".join(sorted({m for h in f.hits for m in h.models})[:8]),
        "근거1": " | ".join(f"[{h.source}] {h.snippet}" for h in top[:1]),
        "근거2": " | ".join(f"[{h.source}] {h.snippet}" for h in top[1:2]),
        "직접생산문구": (f.direct_prod_snippets or [""])[0],
        "파일수": stats["files"],
        "파싱실패": len(stats["errors"]),
        "대상아님": len(stats.get("skipped", [])),
        "OCR": len(stats.get("ocr", [])),
        "M사유": getattr(f, "m_reason", "") if f.grade == "M" or getattr(f, "m_reason", "") else "",
        "URL": meta.get("bidNtceDtlUrl", ""),
    }


def load_detail(nid: str) -> dict:
    dp = DATA / "detail" / f"{nid}.json"
    try:
        return json.loads(dp.read_text()) if dp.exists() else {}
    except (OSError, json.JSONDecodeError):
        return {}


def classify_institution(meta: dict, detail: dict) -> dict | None:
    """g2b.institution.classify 가 있으면 그 결과, 없으면 None(미적용)."""
    try:
        from . import institution
    except ImportError:
        return None
    fn = getattr(institution, "classify", None)
    if fn is None:
        return None
    try:
        return fn(meta, detail)
    except Exception as e:  # noqa: BLE001 — 판정 모듈 오류는 M 판정을 막지 않는다
        return {"public": None, "regime": None, "kind": "오류", "reason": f"{type(e).__name__}: {e}"}


ATTACH_STATES = ("받음", "원래 없음", "받지 못함")


def attach_status(meta: dict, detail: dict) -> tuple[str, str, str]:
    """(attach_state, 사유, 공고 종류). 수집 묶음이 기록한 값을 쓰고, 예전 행은 browser.classify_attach 로 같은 기준 분류."""
    fetch = meta.get("fetch") or {}
    kind = fetch.get("kind") or ""
    if kind.endswith(".do"):  # 예전 행: 엔드포인트 이름
        try:
            from .browser import kind_name

            kind = kind_name(kind)
        except ImportError:
            pass
    if not kind and detail.get("dmItemMap"):
        kind = "표준"
    if fetch.get("attach_state"):
        return fetch["attach_state"], fetch.get("attach_note", ""), kind
    if not meta:
        return "", "", kind
    try:
        from .browser import classify_attach
    except ImportError:
        return "", "browser.classify_attach 없음", kind
    try:
        st, note = classify_attach(kind, int(fetch.get("files") or 0), fetch.get("downloads") or [],
                                   fetch.get("error") or "", detail)
    except Exception as e:  # noqa: BLE001
        return "", f"분류 오류 {e}", kind
    return st, note, kind


def undecidable(state: str, kind: str, note: str) -> str:
    """탐지 대상에서 뺄 사유(없으면 빈 문자열)."""
    if kind.startswith("연계기관"):
        return f"연계기관 공고 — {note or '첨부가 원문 시스템에 있음'}"
    if state == "받지 못함":
        return f"첨부를 받지 못함 — {note}"
    return ""


def m_rule(f, comp, price, body, title, inst) -> tuple[bool, str]:
    """M 등급 판정: detect.m_candidate(파싱·탐지 묶음)가 있으면 그것을, 없으면 예전 규칙 + 기관 판정."""
    fn = getattr(detect, "m_candidate", None)
    if fn is not None:
        return fn(f, comp, price, body, title, inst)
    if (f.grade == "-" and comp and not f.direct_prod and not f.mfg_only and price >= 10_000_000
            and len(body) >= 5000 and not EXEMPT.search(body)
            and not re.search(r"재공고|재입찰", title) and not detect.SKIP_TITLE.search(title)):
        if inst and inst.get("public") is False:
            return False, f"판로지원법 적용 대상 아님: {inst.get('kind')} — {inst.get('reason')}"
        return True, f"경쟁제품 {', '.join(comp)}"
    return False, ""


def _scan(folders: list[Path], notices: dict, tag: str):
    rows, findings = [], {}
    old_path = DATA / f"findings_{tag}.json"
    try:
        old = json.loads(old_path.read_text()) if old_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        old = {}
    for folder in folders:
        nid = folder.name
        meta = notices.get(nid, {})
        docs, stats = _scan_folder(folder, TEXT / tag / nid)
        if meta.get("bidNtceNm"):
            docs.append(("공고명", meta["bidNtceNm"]))
        f = detect.analyze(docs, title=meta.get("bidNtceNm", ""))
        detail = load_detail(nid)
        a_state, a_note, a_kind = attach_status(meta, detail)
        undec = undecidable(a_state, a_kind, a_note)
        raw_grade = f.grade
        if undec:
            f.grade = "-"  # 근거 문서가 빠졌으니 등급을 매기지 않는다('판단 불가'로 따로 셈)
        comp, price = competition_items(nid)
        # M: 경쟁제품인데 중소기업자간 경쟁·직접생산·제조 제한이 어디에도 없음(추정가격 1천만원 이상)
        # 첨부가 거의 없으면 판단 불가, 우선구매 대상(우수제품 등)은 시행령 제7조제1항제1호 예외
        body = " ".join(t for _, t in docs)
        title = meta.get("bidNtceNm", "") or ""
        inst = classify_institution(meta, detail)
        is_m, m_reason = (False, "") if undec else m_rule(f, comp, price, body, title, inst)
        if is_m:
            f.grade = "M"
        f.m_reason = m_reason
        f.comp, f.price = comp, price
        row = _row(nid, meta, f, stats)
        row["첨부상태"], row["판단불가"] = a_state, undec
        rows.append(row)
        findings[nid] = {
            "meta": {k: meta.get(k) for k in META_FIELDS},
            "grade": f.grade,
            "direct_prod": f.direct_prod_snippets,
            "mfg_only": f.mfg_only,
            "competition_items": comp,
            "price": price,
            "hits": [asdict(h) for h in f.hits],
            "parse_errors": stats["errors"],
        }
        if stats.get("skipped"):
            findings[nid]["parse_skipped"] = stats["skipped"]
        if inst is not None:
            findings[nid]["institution"] = inst
        if m_reason:
            findings[nid]["m_reason"] = m_reason
            if not is_m:
                findings[nid]["m_excluded"] = m_reason
        if a_state:
            findings[nid]["attach_state"] = a_state
            findings[nid]["attach_note"] = a_note
        findings[nid]["fetch_kind"] = a_kind
        if undec:
            findings[nid]["undecidable"] = undec
            if raw_grade != "-":
                findings[nid]["grade_raw"] = raw_grade
        prev = old.get(nid) or {}
        if prev.get("llm") and prev.get("grade") == f.grade and len(prev.get("hits") or []) == len(f.hits):
            findings[nid]["llm"] = prev["llm"]  # 근거가 같으면 이전 LLM 판정을 유지(재호출 비용 절약)
    if not rows:
        print("검사할 폴더가 없습니다.")
        return
    _write_report(rows, findings, DATA / f"report_{tag}.csv", DATA / f"findings_{tag}.json")


def cmd_scan(a):
    folders = sorted(p for p in RAW.iterdir() if p.is_dir()) if RAW.exists() else []
    _scan(folders, _load_notices(), "g2b")
    if getattr(a, "llm", False):
        print(apply_llm())


def _docs_from_cache(nid: str, tag: str = "g2b") -> list[tuple[str, str]]:
    d = TEXT / tag / nid
    return [(p.name[:-4], p.read_text(errors="replace")) for p in sorted(d.glob("*.txt"))] if d.is_dir() else []


def apply_llm(findings_path: Path | None = None, grades=G.LLM, only: set[str] | None = None, limit: int = 50) -> dict:
    """A/T/M/B 후보에 LLM 2차 판정을 붙인다(선택 기능). 모듈·키가 없으면 건너뛴다.

    반환: {"status": "적용"|"미적용", "reason", "judged", "failed"}
    """
    try:
        from . import llm_judge
    except ImportError:
        return {"status": "미적용", "reason": "g2b.llm_judge 모듈 없음", "judged": 0, "failed": 0}
    if not hasattr(llm_judge, "judge"):
        return {"status": "미적용", "reason": "llm_judge.judge 없음", "judged": 0, "failed": 0}
    try:
        if hasattr(llm_judge, "available") and not llm_judge.available():
            return {"status": "미적용", "reason": "LLM 사용 불가(API 키 없음 등)", "judged": 0, "failed": 0}
    except Exception as e:  # noqa: BLE001
        return {"status": "미적용", "reason": f"available() 오류 {e}", "judged": 0, "failed": 0}
    fp = findings_path or (DATA / "findings_g2b.json")
    findings = json.loads(fp.read_text())
    judged = failed = 0
    for nid, v in findings.items():
        if v.get("grade") not in grades or v.get("llm") or (only is not None and nid not in only):
            continue
        if judged + failed >= limit:
            break
        try:
            r = llm_judge.judge(nid, v, _docs_from_cache(nid))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  LLM 판정 실패 {nid}: {type(e).__name__}: {e}")
            continue
        if r:
            v["llm"] = r
            judged += 1
    fp.write_text(json.dumps(findings, ensure_ascii=False, indent=1))
    return {"status": "적용", "reason": "", "judged": judged, "failed": failed}


def cmd_scan_dir(a):
    base = Path(a.path).resolve()
    subs = sorted(p for p in base.iterdir() if p.is_dir())
    _scan(subs or [base], {}, "local")


def add_parsers(sub):
    s = sub.add_parser("scan", help="수집된 공고 전체를 파싱·탐지")
    s.add_argument("--llm", action="store_true", help="A/T/M/B 후보에 LLM 2차 판정(키·모듈 없으면 건너뜀)")
    s.set_defaults(fn=cmd_scan)
    d = sub.add_parser("scan-dir", help="직접 받은 파일 폴더를 파싱·탐지")
    d.add_argument("path")
    d.set_defaults(fn=cmd_scan_dir)
